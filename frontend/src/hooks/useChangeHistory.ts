import { useState, useCallback, useRef, useEffect } from 'react';
import type {
  Channel,
  ChangedField,
  ChangeRecord,
  NewChangeRecord,
  SavePoint,
  HistoryState,
} from '../types';
import * as api from '../services/api';
import { HttpError } from '../services/httpClient';
import { numbersAgree } from '../utils/channelNumberConcurrency';
import { createSnapshot } from '../utils/channelSnapshot';
import { generateId } from '../utils/idGenerator';
import { logger } from '../utils/logger';

const MAX_HISTORY_SIZE = 100;

export interface UseChangeHistoryOptions {
  channels: Channel[];
  onChannelsRestore: (channels: Channel[]) => void;
  onError?: (message: string) => void;
  /**
   * Called when the server refused a step because a channel moved or was
   * deleted after this history recorded it, and after a checkpoint revert.
   * Some of a multi-channel change may already have been written by then, so
   * the caller should re-read the lineup rather than trust the local view.
   *
   * Return the reload's promise: the history stays busy until it settles, so
   * the next undo cannot write while a reload that began before that write
   * is still on its way to the screen.
   */
  onServerChanged?: () => void | Promise<void>;
}

type ChannelSnapshot = ChangeRecord['before'][number];

/** One request of a history step, and the channel fields it sets. */
interface StepWrite {
  fields: readonly string[];
  run: () => Promise<unknown>;
}

/** Channel reads in flight at once while checking a multi-channel step. */
const PRE_READ_CONCURRENCY = 8;

/** A history step found, before writing, to describe a channel that has moved. */
class MovedSinceRecordedError extends Error {}

/** A step the server refused for good. Its message says why, in sentences. */
class UnreplayableStepError extends Error {}

/**
 * Whether `err` means the step can never be replayed as recorded. Kept, such
 * an entry would fail on every press and block the entries behind it.
 */
function isUnreplayable(err: unknown): err is Error {
  return err instanceof MovedSinceRecordedError || err instanceof UnreplayableStepError;
}

/** Fields that point at another object, and what to call it when it is gone. */
const REFERENCED_OBJECTS: Partial<Record<ChangedField, string>> = {
  logo_id: 'logo',
  epg_data_id: 'EPG entry',
  stream_profile_id: 'stream profile',
};

/**
 * `err`, from a write of a history step, as an {@link UnreplayableStepError}
 * when the server refused the step for good, else unchanged:
 *
 * - a 409 with `concurrentNumberChanges`: a channel moved since;
 * - a 404 from the API itself (it carries a JSON `detail`): a channel or
 *   stream in the step was deleted. A bare 404, a proxy answering while ECM
 *   restarts, is not a refusal and the entry stays;
 * - a 400 whose detail names a reference field the failing write set: the
 *   logo, EPG entry or profile it points back to was deleted upstream.
 *
 * `partly` is whether an earlier write of the same step already landed.
 */
function asRefusal(
  err: unknown,
  failingWrite: readonly string[],
  partly: boolean,
  verb: 'restores' | 'applies',
): unknown {
  if (!(err instanceof HttpError)) return err;
  let reason: string | null = null;
  const detail = err.detail;
  if (err.status === 409) {
    const changes = (detail as { concurrentNumberChanges?: unknown } | null | undefined)?.concurrentNumberChanges;
    if (Array.isArray(changes)) reason = err.message;
  } else if (err.status === 404 && detail !== undefined) {
    reason = 'A channel or stream it changes no longer exists.';
  } else if (err.status === 400 && typeof detail === 'string') {
    const field = failingWrite.find((key) => (
      key in REFERENCED_OBJECTS && (detail.startsWith(`${key}:`) || detail.includes(` ${key}:`))
    ));
    if (field !== undefined) {
      reason = `The ${REFERENCED_OBJECTS[field as ChangedField]} it ${verb} no longer exists.`;
    }
  }
  if (reason === null) return err;
  return new UnreplayableStepError(
    partly ? `${reason} Part of it may already have been applied.` : reason,
  );
}

/**
 * The PATCH that moves one channel of a channel-field step from `from` to `to`.
 *
 * Only what the operator submitted (`change.changedFields`) is written. `to`
 * may be the server's response to that submission, which also carries changes
 * made upstream after the list loaded; those are not the operator's to undo.
 *
 * DECISION: every field but the number is last-writer-wins on undo and redo.
 * These are immediate actions the operator starts by hand, and the only field
 * the server can check against a baseline is the number. A logo somebody
 * else set on the same field since is overwritten. The number always carries
 * the number `from` recorded as its baseline, so a channel moved since is
 * refused rather than moved back.
 *
 * A rename that left the number alone sends only the name, so a renumber made
 * since cannot block undoing it. A recorded field that did not change is not
 * sent. `null` for a step that writes no channel field (the stream steps), or
 * one with nothing left to write; and for an Edit Channel modal step that did
 * not record what was submitted, which the caller refuses rather than guess.
 */
function channelPatch(
  change: Pick<ChangeRecord, 'type' | 'changedFields'>,
  from: ChannelSnapshot,
  to: ChannelSnapshot,
): { data: Partial<Channel>; baseline?: api.ChannelNumberBaseline } | null {
  const submitted = change.changedFields;
  const baseline = { expectedNumber: from.channel_number ?? null };
  const numberMoves = !numbersAgree(from.channel_number ?? null, to.channel_number ?? null);
  if (change.type === 'channel_reorder') {
    return { data: { channel_number: to.channel_number }, baseline };
  }
  if (change.type === 'channel_number_update' || change.type === 'channel_name_update') {
    const writesName = submitted === undefined || submitted.includes('name');
    const writesNumber = numberMoves && (submitted === undefined || submitted.includes('channel_number'));
    const data: Partial<Channel> = {
      ...(writesNumber && { channel_number: to.channel_number }),
      ...(writesName && { name: to.name }),
    };
    if (Object.keys(data).length === 0) return null;
    return writesNumber ? { data, baseline } : { data };
  }
  if (change.type === 'channel_metadata_update') {
    if (submitted === undefined) return null;
    const changed = submitted.filter((field) => (
      field !== 'channel_number' && field in from && field in to && from[field] !== to[field]
    ));
    const data = Object.fromEntries(changed.map((field) => [field, to[field]])) as Partial<Channel>;
    if (numberMoves && submitted.includes('channel_number')) {
      return { data: { channel_number: to.channel_number, ...data }, baseline };
    }
    return changed.length > 0 ? { data } : null;
  }
  return null;
}

/**
 * `channel` as a step leaves it when it moves the channel from `from` to `to`.
 * Only the fields the step writes change, so the view never shows a value
 * (a group, say) the step did not put on the server.
 */
function showStep(
  channel: Channel,
  change: ChangeRecord,
  from: ChannelSnapshot,
  to: ChannelSnapshot,
): Channel {
  const { type } = change;
  if (type === 'stream_add' || type === 'stream_remove' || type === 'stream_reorder') {
    return { ...channel, streams: [...to.streams] };
  }
  const patch = channelPatch(change, from, to);
  return patch ? { ...channel, ...patch.data } : channel;
}

/** `channels` as `change` leaves them, run forward (redo) or backward (undo). */
function showChange(channels: Channel[], change: ChangeRecord, direction: 'forward' | 'backward'): Channel[] {
  return channels.map((channel) => {
    const before = change.before.find((snapshot) => snapshot.id === channel.id);
    const after = change.after.find((snapshot) => snapshot.id === channel.id);
    if (!before || !after) return channel;
    return direction === 'forward'
      ? showStep(channel, change, before, after)
      : showStep(channel, change, after, before);
  });
}

function formatNumber(value: number | null): string {
  return value === null ? 'no number' : String(value);
}

/**
 * Refuse a step that writes several channels' numbers when any of them has
 * moved, before the first write.
 *
 * Each PATCH is still checked by the server, but a refusal there lands after
 * the earlier channels were written. Reading them all first narrows that to the
 * window between these reads and the writes; nothing upstream offers a
 * conditional write across several channels, so it cannot be closed.
 */
async function refuseIfMoved(
  writes: { channelId: number; expectedNumber: number | null }[],
): Promise<void> {
  // One problem per write, in step order; `null` where the channel still holds
  // the number the step recorded.
  const problems: (string | null)[] = new Array(writes.length).fill(null);
  let next = 0;
  // Set by the first read that fails outright. The step is lost from then on,
  // so the other workers stop rather than keep reading for nothing.
  let failed = false;
  const readNext = async (): Promise<void> => {
    while (!failed && next < writes.length) {
      const index = next;
      next += 1;
      const { channelId, expectedNumber } = writes[index];
      let current: number | null;
      try {
        current = (await api.getChannel(channelId)).channel_number ?? null;
      } catch (err) {
        // Deleted upstream since the step was recorded: there is nothing to
        // put a number back on, and writing the rest would leave the step
        // half applied. Only the API's own 404 says so (it carries a JSON
        // detail); a bare proxy 404, or any other read failure, is not a
        // refusal.
        if (err instanceof HttpError && err.status === 404 && err.detail !== undefined) {
          problems[index] = `channel ${channelId} no longer exists`;
          continue;
        }
        failed = true;
        throw err;
      }
      if (!numbersAgree(current, expectedNumber)) {
        problems[index] = `channel ${channelId} is on channel number ${formatNumber(current)}, `
          + `and this step expected ${formatNumber(expectedNumber)}`;
      }
    }
  };
  await Promise.all(
    Array.from({ length: Math.min(PRE_READ_CONCURRENCY, writes.length) }, readNext),
  );
  const moved = problems.filter((problem): problem is string => problem !== null);
  if (moved.length > 0) {
    throw new MovedSinceRecordedError(
      `${moved.length === 1 ? 'Channel was' : 'Channels were'} not renumbered: `
      + `${moved.join('; ')}. Somebody else changed it. Nothing in this step was changed.`,
    );
  }
}

/**
 * `prev` with new stacks, recomputing whether anything is unsaved since the
 * latest surviving save point.
 *
 * Save points past the new end of `past` are dropped. So is every save point at
 * or after `droppedFrom`, the lowest index in `prev.past` of an entry removed
 * without being undone: its snapshot holds that entry's channel at a number the
 * server no longer has, and reverting to it would undo nothing and then show
 * that number anyway.
 */
function withStacks(
  prev: HistoryState,
  past: ChangeRecord[],
  future: ChangeRecord[],
  droppedFrom: number = Infinity,
): HistoryState {
  const savePoints = prev.savePoints.filter(
    (sp) => sp.historyIndex <= past.length && sp.historyIndex < droppedFrom,
  );
  return { ...prev, past, future, savePoints, hasUnsavedChanges: unsavedAt(savePoints, past.length) };
}

/**
 * Whether the history at `head` (the length of `past`) has changes since the
 * highest save point at or below it. A save point above the head is one an
 * undo stepped back past; it is still reachable by redo, so it is kept, but it
 * is not the one the operator is working from. Highest by position, not the
 * newest: one created after an undo is appended below older ones.
 */
function unsavedAt(savePoints: SavePoint[], head: number): boolean {
  const saved = savePoints.reduce(
    (highest, sp) => (sp.historyIndex <= head && sp.historyIndex > highest ? sp.historyIndex : highest),
    0,
  );
  return head !== saved;
}

export interface UseChangeHistoryReturn {
  // State
  canUndo: boolean;
  canRedo: boolean;
  undoCount: number;
  redoCount: number;
  savePoints: SavePoint[];
  hasUnsavedChanges: boolean;
  lastChange: ChangeRecord | null;
  isOperationPending: boolean;

  // Actions
  recordChange: (change: NewChangeRecord) => void;
  undo: () => Promise<void>;
  redo: () => Promise<void>;

  // Save Points
  createSavePoint: (name?: string) => void;
  revertToSavePoint: (savePointId: string) => Promise<void>;
  deleteSavePoint: (savePointId: string) => void;

  // Session management
  initializeBaseline: (channels: Channel[]) => void;
  clearHistory: () => void;
}

export function useChangeHistory({
  channels,
  onChannelsRestore,
  onError,
  onServerChanged,
}: UseChangeHistoryOptions): UseChangeHistoryReturn {
  const [history, setHistory] = useState<HistoryState>({
    baseline: [],
    past: [],
    future: [],
    savePoints: [],
    hasUnsavedChanges: false,
  });

  const [isOperationPending, setIsOperationPending] = useState(false);

  // Track channel state by ID for quick lookups
  const channelMapRef = useRef<Map<number, Channel>>(new Map());

  // Update channel map when channels change
  useEffect(() => {
    channelMapRef.current = new Map(channels.map((ch) => [ch.id, ch]));
  }, [channels]);

  // Ask the caller to re-read the lineup and wait for it, so a history step
  // that writes next cannot be painted over by this older read. A failed
  // reload is the caller's to report; the step it followed is already done.
  const reloadFromServer = useCallback(async () => {
    try {
      await onServerChanged?.();
    } catch (err) {
      logger.error('Channel reload after a history step failed:', err);
    }
  }, [onServerChanged]);

  // Take the session baseline once the first channel load has finished.
  //
  // Only the baseline is set. The operator can save an edit while that load is
  // still running, and the edit is on the server by the time it is recorded;
  // clearing the stacks here would leave it impossible to undo (bead hjtln.4).
  // Each entry carries its own before and after, so an entry recorded first
  // undoes the same as one recorded after.
  const initializeBaseline = useCallback((initialChannels: Channel[]) => {
    const baseline = initialChannels.map(createSnapshot);
    setHistory((prev) => ({ ...prev, baseline }));
  }, []);

  // Record a change
  const recordChange = useCallback(
    (change: NewChangeRecord) => {
      const record: ChangeRecord = {
        ...change,
        id: generateId(),
        timestamp: Date.now(),
      };

      setHistory((prev) => {
        let newPast = [...prev.past, record];

        // A new change ends the redo line, and with it every save point an
        // undo stepped back past (bead hjtln.2): those positions belong to a
        // history that no longer exists, and the new one would grow back over
        // them and make them look valid. A save point at the head itself is
        // the state this change starts from, and stays.
        let savePoints = prev.savePoints.filter((sp) => sp.historyIndex <= prev.past.length);

        // Trim oldest entries if exceeding limit
        if (newPast.length > MAX_HISTORY_SIZE) {
          const trimmedCount = newPast.length - MAX_HISTORY_SIZE;
          newPast = newPast.slice(-MAX_HISTORY_SIZE);

          // Update save point indices
          savePoints = savePoints
            .map((sp) => ({ ...sp, historyIndex: sp.historyIndex - trimmedCount }))
            .filter((sp) => sp.historyIndex >= 0);
        }

        return {
          ...prev,
          past: newPast,
          future: [], // Clear redo stack on new change
          savePoints,
          hasUnsavedChanges: true,
        };
      });
    },
    []
  );

  /**
   * Run a step's writes in order. A refusal is classified here, where it is
   * known which fields the failing write set and whether an earlier write of
   * the same step already landed (see `asRefusal`).
   */
  const runWrites = useCallback(
    async (writes: StepWrite[], verb: 'restores' | 'applies'): Promise<void> => {
      let landed = 0;
      for (const write of writes) {
        try {
          await write.run();
        } catch (err) {
          throw asRefusal(err, write.fields, landed > 0, verb);
        }
        landed += 1;
      }
    },
    []
  );

  /**
   * The writes that move `change` from one end to the other, in order:
   * `backward` (undo) from `after` to `before`, `forward` (redo) the other
   * way. A channel that is no longer listed is skipped.
   */
  const stepWrites = useCallback(
    (change: ChangeRecord, direction: 'forward' | 'backward'): StepWrite[] => {
      const writes: StepWrite[] = [];
      const targets = direction === 'backward' ? change.before : change.after;
      const sources = direction === 'backward' ? change.after : change.before;
      for (const target of targets) {
        const source = sources.find((snapshot) => snapshot.id === target.id);
        if (!source) continue;
        if (!channelMapRef.current.has(target.id)) {
          logger.warn(
            `Channel ${target.id} no longer exists, skipping ${direction === 'backward' ? 'undo' : 'redo'} for this channel`
          );
          continue;
        }
        const id = target.id;
        switch (change.type) {
          case 'channel_number_update':
          case 'channel_name_update':
          case 'channel_metadata_update':
          case 'channel_reorder': {
            // The number the other end left the channel on is the baseline: a
            // channel moved since then is refused rather than overwritten.
            const patch = channelPatch(change, source, target);
            if (patch) {
              writes.push({
                fields: Object.keys(patch.data),
                run: () => api.updateChannel(id, patch.data, patch.baseline),
              });
            }
            break;
          }
          case 'stream_add':
          case 'stream_remove': {
            // Streams on the source end and not on the target end come off;
            // the reverse go on. Undoing a removal also puts the order back.
            const adding = target.streams.filter((streamId) => !source.streams.includes(streamId));
            const removing = source.streams.filter((streamId) => !target.streams.includes(streamId));
            for (const streamId of removing) {
              writes.push({ fields: [], run: () => api.removeStreamFromChannel(id, streamId) });
            }
            for (const streamId of adding) {
              writes.push({ fields: [], run: () => api.addStreamToChannel(id, streamId) });
            }
            if (change.type === 'stream_remove' && direction === 'backward' && target.streams.length > 0) {
              writes.push({ fields: [], run: () => api.reorderChannelStreams(id, target.streams) });
            }
            break;
          }
          case 'stream_reorder':
            writes.push({ fields: [], run: () => api.reorderChannelStreams(id, target.streams) });
            break;
        }
      }
      return writes;
    },
    []
  );

  // Execute reverse operation for undo
  const executeReverseOperation = useCallback(
    async (change: ChangeRecord): Promise<void> => {
      if (change.type === 'channel_metadata_update' && change.changedFields === undefined) {
        // Without the submitted keys there is no telling the operator's edit
        // from what changed upstream, and guessing is how undo overwrote
        // other callers' changes (review B1).
        throw new Error('This change did not record which fields were submitted.');
      }
      const numberWrites = change.before.flatMap((beforeSnapshot) => {
        const afterSnapshot = change.after.find((a) => a.id === beforeSnapshot.id);
        if (!afterSnapshot || !channelMapRef.current.has(beforeSnapshot.id)) return [];
        const patch = channelPatch(change, afterSnapshot, beforeSnapshot);
        return patch?.baseline ? [{ channelId: beforeSnapshot.id, ...patch.baseline }] : [];
      });
      // One write is checked by the server before it lands; see refuseIfMoved.
      if (numberWrites.length > 1) await refuseIfMoved(numberWrites);
      await runWrites(stepWrites(change, 'backward'), 'restores');
    },
    [runWrites, stepWrites]
  );

  // Execute forward operation for redo
  const executeForwardOperation = useCallback(
    async (change: ChangeRecord): Promise<void> => {
      if (change.type === 'channel_metadata_update' && change.changedFields === undefined) {
        throw new Error('This change did not record which fields were submitted.');
      }
      const numberWrites = change.after.flatMap((afterSnapshot) => {
        const beforeSnapshot = change.before.find((b) => b.id === afterSnapshot.id);
        if (!beforeSnapshot || !channelMapRef.current.has(afterSnapshot.id)) return [];
        const patch = channelPatch(change, beforeSnapshot, afterSnapshot);
        return patch?.baseline ? [{ channelId: afterSnapshot.id, ...patch.baseline }] : [];
      });
      if (numberWrites.length > 1) await refuseIfMoved(numberWrites);
      await runWrites(stepWrites(change, 'forward'), 'applies');
    },
    [runWrites, stepWrites]
  );

  // Undo last change
  const undo = useCallback(async () => {
    if (isOperationPending) return;
    const lastChange = history.past[history.past.length - 1];
    if (!lastChange) return;

    setIsOperationPending(true);

    // Store original channels for rollback
    const originalChannels = [...channels];

    onChannelsRestore(showChange(channels, lastChange, 'backward'));

    try {
      await executeReverseOperation(lastChange);

      // Success. By id, not by position: the operator can record a change
      // while this PATCH is in flight, and it is not the entry undone. Such a
      // newer change ends the redo line, as recording one always does.
      setHistory((prev) => {
        const index = prev.past.findIndex((entry) => entry.id === lastChange.id);
        const past = prev.past.filter((entry) => entry.id !== lastChange.id);
        if (index !== -1 && index === prev.past.length - 1) {
          // Save points above the new head stay: redo can return to them.
          return {
            ...prev,
            past,
            future: [...prev.future, lastChange],
            hasUnsavedChanges: unsavedAt(prev.savePoints, past.length),
          };
        }
        // A change recorded meanwhile now sits where the undone entry was, so
        // every save point taken above that entry described a history that
        // held it, and goes (bead hjtln.2).
        return withStacks(prev, past, prev.future, index === -1 ? Infinity : index + 1);
      });
    } catch (err) {
      logger.error('Failed to undo change:', err);

      // Rollback UI to original state
      onChannelsRestore(originalChannels);

      if (isUnreplayable(err)) {
        // The entry no longer describes the server (a channel moved or was
        // deleted), so it can never be replayed as recorded: kept, it would
        // fail on every press and block the entries behind it; moved to redo,
        // it would claim an undo that did not happen. It is dropped, and the
        // lineup re-read.
        setHistory((prev) => {
          const dropped = prev.past.findIndex((entry) => entry.id === lastChange.id);
          return withStacks(
            prev,
            prev.past.filter((entry) => entry.id !== lastChange.id),
            prev.future,
            dropped === -1 ? Infinity : dropped,
          );
        });
        onError?.(`Could not undo "${lastChange.description}": ${err.message} It was removed from the undo history.`);
        await reloadFromServer();
      } else {
        onError?.(`Failed to undo: ${lastChange.description}`);
      }
    } finally {
      setIsOperationPending(false);
    }
  }, [
    isOperationPending,
    history.past,
    channels,
    onChannelsRestore,
    executeReverseOperation,
    onError,
    reloadFromServer,
  ]);

  // Redo previously undone change
  const redo = useCallback(async () => {
    if (isOperationPending) return;
    const nextChange = history.future[history.future.length - 1];
    if (!nextChange) return;

    setIsOperationPending(true);

    // Store original channels for rollback
    const originalChannels = [...channels];

    onChannelsRestore(showChange(channels, nextChange, 'forward'));

    try {
      await executeForwardOperation(nextChange);

      // Success. Removed from redo by id, for the reason undo removes by id;
      // its write landed last, so it is the newest entry.
      setHistory((prev) => {
        const past = [...prev.past, nextChange];
        return {
          ...prev,
          past,
          future: prev.future.filter((entry) => entry.id !== nextChange.id),
          hasUnsavedChanges: unsavedAt(prev.savePoints, past.length),
        };
      });
    } catch (err) {
      logger.error('Failed to redo change:', err);

      // Rollback UI to original state
      onChannelsRestore(originalChannels);

      if (isUnreplayable(err)) {
        // Dropped for the reason a refused undo is: see `undo`.
        setHistory((prev) => withStacks(
          prev, prev.past, prev.future.filter((entry) => entry.id !== nextChange.id),
        ));
        onError?.(`Could not redo "${nextChange.description}": ${err.message} It was removed from the redo history.`);
        await reloadFromServer();
      } else {
        onError?.(`Failed to redo: ${nextChange.description}`);
      }
    } finally {
      setIsOperationPending(false);
    }
  }, [
    isOperationPending,
    history.future,
    channels,
    onChannelsRestore,
    executeForwardOperation,
    onError,
    reloadFromServer,
  ]);

  // Create save point
  const createSavePoint = useCallback(
    (name?: string) => {
      const savePoint: SavePoint = {
        id: generateId(),
        name: name || `Checkpoint ${history.savePoints.length + 1}`,
        timestamp: Date.now(),
        historyIndex: history.past.length,
        channelSnapshot: channels.map(createSnapshot),
      };

      setHistory((prev) => ({
        ...prev,
        savePoints: [...prev.savePoints, savePoint],
        hasUnsavedChanges: false,
      }));
    },
    [channels, history.past.length, history.savePoints.length]
  );

  // Revert to save point
  const revertToSavePoint = useCallback(
    async (savePointId: string) => {
      if (isOperationPending) return;

      const savePoint = history.savePoints.find((sp) => sp.id === savePointId);
      if (!savePoint) return;

      const changesToUndo = history.past.length - savePoint.historyIndex;

      // Confirm if reverting many changes
      if (changesToUndo > 5) {
        const confirmed = window.confirm(
          `This will undo ${changesToUndo} changes. Are you sure?`
        );
        if (!confirmed) return;
      }

      setIsOperationPending(true);

      // Store original channels for rollback
      const originalChannels = [...channels];

      // Get changes to undo (in reverse order)
      const changesToRevert = history.past.slice(savePoint.historyIndex).reverse();
      let reverted = 0;

      try {
        // Execute reverse operations for each change
        for (const change of changesToRevert) {
          await executeReverseOperation(change);
          reverted += 1;
        }

        // Show only the fields the reverted entries wrote, each as the oldest
        // of them recorded it: run newest first, every entry overwrites what a
        // newer one put back. The save point's own snapshot is not used. A
        // channel or field may have changed outside this history since it was
        // taken, and the server holds that change, not the snapshot. The
        // reload below shows the server's copy of everything.
        onChannelsRestore(changesToRevert.reduce(
          (shown, change) => showChange(shown, change, 'backward'),
          channels,
        ));

        // Past the end of the trimmed history, every later save point is gone.
        setHistory((prev) => withStacks(prev, prev.past.slice(0, savePoint.historyIndex), []));
        await reloadFromServer();
      } catch (err) {
        logger.error('Failed to revert to save point:', err);

        // Rollback UI to original state
        onChannelsRestore(originalChannels);

        if (isUnreplayable(err)) {
          // The entries already reverted are undone on the server, and the
          // refused one can never be replayed as recorded, so all of them
          // leave the history. Older entries were never touched and stay.
          const gone = new Set(changesToRevert.slice(0, reverted + 1).map((change) => change.id));
          setHistory((prev) => {
            const indexes = prev.past.flatMap((entry, index) => (gone.has(entry.id) ? [index] : []));
            return withStacks(
              prev,
              prev.past.filter((entry) => !gone.has(entry.id)),
              [],
              indexes.length > 0 ? Math.min(...indexes) : Infinity,
            );
          });
          onError?.(`Could not revert to checkpoint "${savePoint.name}": ${err.message}`);
          await reloadFromServer();
        } else {
          onError?.(`Failed to revert to checkpoint: ${savePoint.name}`);
        }
      } finally {
        setIsOperationPending(false);
      }
    },
    [
      isOperationPending,
      history.past,
      history.savePoints,
      channels,
      onChannelsRestore,
      executeReverseOperation,
      onError,
      reloadFromServer,
    ]
  );

  // Delete save point
  const deleteSavePoint = useCallback((savePointId: string) => {
    setHistory((prev) => ({
      ...prev,
      savePoints: prev.savePoints.filter((sp) => sp.id !== savePointId),
    }));
  }, []);

  // Clear all history
  const clearHistory = useCallback(() => {
    setHistory((prev) => ({
      ...prev,
      past: [],
      future: [],
      savePoints: [],
      hasUnsavedChanges: false,
    }));
  }, []);

  return {
    canUndo: history.past.length > 0,
    canRedo: history.future.length > 0,
    undoCount: history.past.length,
    redoCount: history.future.length,
    savePoints: history.savePoints,
    hasUnsavedChanges: history.hasUnsavedChanges,
    lastChange: history.past[history.past.length - 1] || null,
    isOperationPending,
    recordChange,
    undo,
    redo,
    createSavePoint,
    revertToSavePoint,
    deleteSavePoint,
    initializeBaseline,
    clearHistory,
  };
}

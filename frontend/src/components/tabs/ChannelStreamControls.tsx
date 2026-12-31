/**
 * Live stream control for one active channel (bead hg8sd): "next stream" and
 * "switch to stream", beside Stop in the Active Channels card.
 *
 * One click switches, with no confirm and no retry. The server reads the
 * channel back and answers confirmed, failed (502) or unconfirmed (504); the
 * result is shown inline. Only streams assigned to the channel are offered,
 * and the server refuses anything else.
 */
import { useEffect, useRef, useState } from 'react';
import * as api from '../../services/api';
import type { StreamSwitchResult } from '../../services/api';
import { HttpError } from '../../services/httpClient';
import type { Stream } from '../../types';
import { logger } from '../../utils/logger';

interface ChannelStreamControlsProps {
  /** Integer channel id; null when the active row could not be matched to a channel. */
  channelId: number | null;
  /** Stream ids assigned to the channel, from the channel list. */
  assignedStreamIds: number[];
  /** The stream the channel is playing now, when known. */
  activeStreamId?: number | null;
  /** False for a signed-in non-administrator. */
  canSwitch: boolean;
  /** Called after any attempt so the Active Channels view refreshes. */
  onSwitched: () => void;
}

interface ShownResult {
  status: StreamSwitchResult['status'];
  message: string;
}

function resultFromError(err: unknown): ShownResult {
  if (err instanceof HttpError && err.detail && typeof err.detail === 'object') {
    const detail = err.detail as Partial<StreamSwitchResult>;
    if (typeof detail.message === 'string' && (detail.status === 'failed' || detail.status === 'unconfirmed')) {
      return { status: detail.status, message: detail.message };
    }
  }
  return { status: 'failed', message: err instanceof Error ? err.message : 'The switch failed.' };
}

function disabledReason(channelId: number | null, assigned: number[], canSwitch: boolean): string | null {
  if (!canSwitch) return "Only an administrator can switch a playing channel's stream.";
  if (channelId === null) return 'ECM could not match this playing channel to a channel, so it cannot switch its stream.';
  if (assigned.length <= 1) return 'This channel has only one stream.';
  return null;
}

export function ChannelStreamControls({
  channelId, assignedStreamIds, activeStreamId, canSwitch, onSwitched,
}: ChannelStreamControlsProps) {
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ShownResult | null>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const [menuStreams, setMenuStreams] = useState<Stream[] | null>(null);
  const [menuError, setMenuError] = useState<string | null>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  const reason = disabledReason(channelId, assignedStreamIds, canSwitch);

  useEffect(() => {
    if (!menuOpen) return;
    const onDocumentClick = (event: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(event.target as Node)) setMenuOpen(false);
    };
    document.addEventListener('mousedown', onDocumentClick);
    return () => document.removeEventListener('mousedown', onDocumentClick);
  }, [menuOpen]);

  const run = async (call: () => Promise<StreamSwitchResult>) => {
    setBusy(true);
    setMenuOpen(false);
    setResult(null);
    try {
      const outcome = await call();
      setResult({ status: outcome.status, message: outcome.message });
    } catch (err) {
      logger.error(`Stats Tab: stream switch failed for channel ${channelId}`, err);
      setResult(resultFromError(err));
    } finally {
      setBusy(false);
      onSwitched();
    }
  };

  const handleNext = () => {
    if (channelId === null) return;
    void run(() => api.switchToNextStream(channelId));
  };

  const handleSwitch = (streamId: number) => {
    if (channelId === null) return;
    void run(() => api.switchToStream(channelId, streamId));
  };

  const toggleMenu = async () => {
    if (menuOpen) {
      setMenuOpen(false);
      return;
    }
    setMenuOpen(true);
    setMenuError(null);
    if (channelId === null) return;
    try {
      setMenuStreams(await api.getChannelStreams(channelId));
    } catch (err) {
      logger.error(`Stats Tab: could not load streams for channel ${channelId}`, err);
      setMenuError('Could not load the channel’s streams.');
    }
  };

  const assigned = new Set(assignedStreamIds);
  const choices = (menuStreams ?? []).filter((s) => assigned.has(s.id));

  return (
    <>
      {result && (
        <span
          className={`stream-switch-result ${result.status}`}
          role="status"
          title={result.message}
          data-testid="stream-switch-result"
        >
          {result.message}
        </span>
      )}
      <button
        onClick={handleNext}
        disabled={reason !== null || busy}
        title={reason ?? 'Switch to the next stream'}
        aria-label="Switch to the next stream"
      >
        <span className="material-icons" aria-hidden="true">skip_next</span>
      </button>
      <div className="stream-switch-menu-anchor" ref={menuRef}>
        <button
          onClick={() => { void toggleMenu(); }}
          disabled={reason !== null || busy}
          title={reason ?? 'Switch to a chosen stream'}
          aria-label="Switch to a chosen stream"
          aria-haspopup="menu"
          aria-expanded={menuOpen}
        >
          <span className="material-icons" aria-hidden="true">swap_horiz</span>
        </button>
        {menuOpen && (
          <div className="stream-switch-menu" role="menu" aria-label="Streams assigned to this channel">
            {menuError && <div className="stream-switch-menu-note">{menuError}</div>}
            {!menuError && menuStreams === null && <div className="stream-switch-menu-note">Loading streams…</div>}
            {choices.map((stream) => {
              const playing = stream.id === activeStreamId;
              return (
                <button
                  key={stream.id}
                  type="button"
                  role="menuitem"
                  className="stream-switch-menu-item"
                  disabled={playing}
                  onClick={() => handleSwitch(stream.id)}
                >
                  {stream.name}
                  {playing ? ' (playing)' : ''}
                </button>
              );
            })}
          </div>
        )}
      </div>
    </>
  );
}

import { logger } from '../utils/logger';
import { memo } from 'react';
import { useSortable } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import type { Stream, StreamStats } from '../types';
import { openInVLC } from '../utils/vlc';
import { CatchupBadge } from './CatchupBadge';
import { RadioBadge } from './RadioBadge';

export interface StreamListItemProps {
  stream: Stream;
  providerName: string | null;
  isEditMode: boolean;
  onRemove: (streamId: number) => void;
  onCopyUrl?: () => void;
  onClearStats?: (streamId: number) => void;
  /** Disables the reset-probe-status button for a non-admin: the clear route is admin-only (bead n9vo6). */
  clearStatsDisabled?: boolean;
  onPreview?: (stream: Stream) => void;
  showStreamUrls?: boolean;
  streamStats?: StreamStats | null;
  strikeThreshold?: number;
  /**
   * bead enhancedchannelmanager-po78p / GH #696 — true when the stream is
   * flagged `is_stale` by Dispatcharr (its own M3U refresh no longer
   * re-matched it in the source playlist). The caller resolves this against
   * a single source of truth (the `/api/streams/stale-ids` set) rather than
   * trusting `stream.is_stale`, which may lag that cache.
   */
  isStale?: boolean;
  /**
   * Bead enhancedchannelmanager-svpj0: mark the stream as radio, or not. Only
   * a custom stream can change; the button shows `radioDisabledReason` and is
   * disabled when it is set. Omitted: no radio button.
   */
  onToggleRadio?: (stream: Stream) => void;
  radioDisabledReason?: string | null;
}

export const StreamListItem = memo(function StreamListItem({
  stream,
  providerName,
  isEditMode,
  onRemove,
  onCopyUrl,
  onClearStats,
  clearStatsDisabled = false,
  onPreview,
  showStreamUrls = true,
  streamStats,
  strikeThreshold = 0,
  isStale = false,
  onToggleRadio,
  radioDisabledReason = null,
}: StreamListItemProps) {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: stream.id, disabled: !isEditMode });

  const style = {
    transform: CSS.Transform.toString(transform),
    transition,
    opacity: isDragging ? 0.5 : 1,
  };

  // Format audio channels for display
  const formatAudioChannels = (channels: number | null) => {
    if (!channels) return null;
    if (channels === 2) return 'Stereo';
    if (channels === 6) return '5.1';
    if (channels === 8) return '7.1';
    return `${channels}ch`;
  };

  // Format resolution for compact display
  const formatResolution = (resolution: string | null) => {
    if (!resolution) return null;
    // Convert "1920x1080" to "1080p", "1280x720" to "720p", etc.
    const match = resolution.match(/(\d+)x(\d+)/);
    if (match) {
      const height = parseInt(match[2], 10);
      if (height >= 2160) return '4K';
      if (height >= 1080) return '1080p';
      if (height >= 720) return '720p';
      if (height >= 480) return '480p';
      return `${height}p`;
    }
    return resolution;
  };

  // Format bitrate for display
  const formatBitrate = (bitrate: number | null) => {
    if (!bitrate) return null;
    const mbps = bitrate / 1000000;
    if (mbps >= 1) {
      return `${mbps.toFixed(1)} Mbps`;
    }
    const kbps = bitrate / 1000;
    return `${kbps.toFixed(0)} kbps`;
  };

  return (
    <div ref={setNodeRef} style={style} className="inline-stream-item">
      {isEditMode && (
        <span
          className="stream-drag-handle"
          {...attributes}
          {...listeners}
          aria-label={`Drag assigned stream ${stream.name} to reorder`}
          title={`Drag assigned stream ${stream.name} to reorder`}
        >
          ⋮⋮
        </span>
      )}
      {stream.logo_url && (
        <img
          src={stream.logo_url}
          alt=""
          className="stream-logo-small"
          onError={(e) => {
            (e.target as HTMLImageElement).style.display = 'none';
          }}
        />
      )}
      <div className="inline-stream-info">
        <span className="inline-stream-name">{stream.name}</span>
        <div className="inline-stream-details">
        {/* Stream metadata tags */}
        {streamStats && streamStats.probe_status === 'success' && (
          <span className="stream-metadata">
            {streamStats.resolution && (
              <span className="meta-tag resolution" title={streamStats.resolution}>
                {formatResolution(streamStats.resolution)}
              </span>
            )}
            {streamStats.fps && (
              <span className="meta-tag fps" title={`${streamStats.fps} fps`}>
                {parseFloat(streamStats.fps).toFixed(0)}fps
              </span>
            )}
            {streamStats.video_bitrate && (
              <span className="meta-tag bitrate" title={`Video bitrate: ${formatBitrate(streamStats.video_bitrate)}`}>
                {formatBitrate(streamStats.video_bitrate)}
              </span>
            )}
            {streamStats.video_codec && (
              <span className="meta-tag codec" title={`Video: ${streamStats.video_codec}`}>
                {streamStats.video_codec}
              </span>
            )}
            {streamStats.audio_codec && (
              <span className="meta-tag audio-codec" title={`Audio codec: ${streamStats.audio_codec.toUpperCase()}`}>
                {streamStats.audio_codec.toUpperCase()}
              </span>
            )}
            {streamStats.audio_channels && (
              <span className="meta-tag audio" title={`${streamStats.audio_channels} channels`}>
                {formatAudioChannels(streamStats.audio_channels)}
              </span>
            )}
          </span>
        )}
        {/* Provider-stale indicator: Dispatcharr no longer lists this stream
            in the source playlist (bead enhancedchannelmanager-po78p / GH
            #696). Distinct from probe status below — a stale stream may
            still pass every probe it gets. */}
        {isStale && (
          <span
            className="meta-tag stream-stale"
            title={stream.last_seen ? `No longer listed by provider — last seen ${stream.last_seen}` : 'No longer listed by provider (stale)'}
          >
            <span className="material-icons">history</span>
            STALE
          </span>
        )}
        {/* Catch-up (timeshift) support — bead enhancedchannelmanager-sy1sz.
            Renders only when Dispatcharr flags the stream is_catchup. */}
        <CatchupBadge isCatchup={stream.is_catchup} catchupDays={stream.catchup_days} />
        {/* Radio stream — bead enhancedchannelmanager-svpj0. */}
        <RadioBadge isRadio={stream.is_radio} />
        {/* Probe status indicator for failed/timeout */}
        {streamStats && (streamStats.probe_status === 'failed' || streamStats.probe_status === 'timeout') && (
          <span
            className={`meta-tag probe-${streamStats.probe_status} probe-warning-summary`}
            title={streamStats.error_message || `Probe ${streamStats.probe_status}`}
            aria-label={`Probe ${streamStats.probe_status}. ${streamStats.error_message || `Probe ${streamStats.probe_status}`}.${streamStats.consecutive_failures > 0 && strikeThreshold > 0 ? ` ${streamStats.consecutive_failures} of ${strikeThreshold} strikes.` : ''}`}
          >
            <span className="material-icons" aria-hidden="true">error_outline</span>
            <span>Probe {streamStats.probe_status}</span>
            {streamStats.consecutive_failures > 0 && strikeThreshold > 0 && (
              <span aria-hidden="true"> • {streamStats.consecutive_failures}/{strikeThreshold}</span>
            )}
          </span>
        )}
        {/* ECM-side probe error: not stream evidence, never a strike (q7yir) */}
        {streamStats?.probe_status === 'error' && (
          <span
            className="meta-tag probe-error probe-warning-summary"
            title={`ECM-side probe error, not counted as a strike: ${streamStats.error_message || 'Unknown error'}`}
            aria-label={`Probe error (ECM-side, not counted as a strike). ${streamStats.error_message || 'Unknown error'}.`}
          >
            <span className="material-icons" aria-hidden="true">report_problem</span>
            <span>Probe error</span>
          </span>
        )}
        {/* Black screen indicator */}
        {streamStats && streamStats.probe_status === 'success' && streamStats.is_black_screen && (
          <span className="meta-tag probe-black-screen" title="Black screen detected">
            <span className="material-icons">videocam_off</span>
          </span>
        )}
        {/* Low FPS indicator */}
        {streamStats && streamStats.probe_status === 'success' && streamStats.is_low_fps && (
          <span className="meta-tag probe-low-fps" title={`Low FPS detected (${streamStats.fps} FPS)`}>
            <span className="material-icons">slow_motion_video</span>
          </span>
        )}
        {streamStats?.probe_status === 'success' && streamStats.is_low_bitrate && (
          <span className="meta-tag probe-low-fps" title="Low bitrate detected for this resolution">
            <span className="material-icons">speed</span>
          </span>
        )}
        {streamStats?.probe_status === 'success' && streamStats.is_unstable === true && (
          <span className="meta-tag probe-low-fps" title="Unstable playback: frequent in-place reconnects in Playback Probe">
            <span className="material-icons">sync_problem</span>
          </span>
        )}
        {streamStats?.probe_status === 'success' && streamStats.is_stalled === true && (
          <span className="meta-tag probe-low-fps" title="Stalled: delivery stopped during the probe's bitrate sample">
            <span className="material-icons">hourglass_empty</span>
          </span>
        )}
        {/* Strike count badge */}
        {streamStats && streamStats.probe_status !== 'failed' && streamStats.probe_status !== 'timeout' && streamStats.consecutive_failures > 0 && strikeThreshold > 0 && (
          <span
            className={`meta-tag strike-count${streamStats.consecutive_failures >= strikeThreshold ? ' strike-exceeded' : ''}`}
            title={`${streamStats.consecutive_failures} consecutive failure${streamStats.consecutive_failures !== 1 ? 's' : ''} (threshold: ${strikeThreshold})`}
          >
            <span className="material-icons">gavel</span>
            {streamStats.consecutive_failures}/{strikeThreshold}
          </span>
        )}
        {showStreamUrls && stream.url && (
          <span className="inline-stream-url" title={stream.url}>
            {stream.url}
          </span>
        )}
        {providerName && <span className="inline-stream-provider">{providerName}</span>}
        </div>
      </div>
      <div className="inline-stream-actions">
      {stream.url && onPreview && (
        <button
          className="preview-btn"
          onClick={(e) => {
            e.stopPropagation();
            onPreview(stream);
          }}
          title="Preview stream in browser"
          aria-label="Preview stream in browser"
        >
          <span className="material-icons" aria-hidden="true">visibility</span>
        </button>
      )}
      {stream.url && (
        <button
          className="vlc-btn"
          onClick={(e) => {
            e.stopPropagation();
            openInVLC(stream.url!, stream.name);
          }}
          title="Open in VLC"
          aria-label="Open in VLC"
        >
          <span className="material-icons" aria-hidden="true">play_circle</span>
        </button>
      )}
      {onClearStats && streamStats && (streamStats.probe_status === 'failed' || streamStats.probe_status === 'timeout' || streamStats.probe_status === 'error') && (
        <button
          className="clear-stats-btn"
          onClick={(e) => {
            e.stopPropagation();
            logger.debug('Clear stats button clicked for stream:', stream.id);
            onClearStats(stream.id);
          }}
          disabled={clearStatsDisabled}
          title={clearStatsDisabled ? 'Only an administrator can reset probe status.' : 'Reset probe status'}
          aria-label="Reset probe status"
        >
          <span className="material-icons" aria-hidden="true">restart_alt</span>
        </button>
      )}
      {onToggleRadio && (
        <button
          className="radio-toggle-btn"
          onClick={(e) => {
            e.stopPropagation();
            onToggleRadio(stream);
          }}
          disabled={radioDisabledReason !== null}
          aria-pressed={stream.is_radio === true}
          title={radioDisabledReason ?? (stream.is_radio ? 'Mark as not radio' : 'Mark as radio')}
          aria-label={stream.is_radio ? 'Mark stream as not radio' : 'Mark stream as radio'}
        >
          <span className="material-icons" aria-hidden="true">{stream.is_radio ? 'radio' : 'radio_button_unchecked'}</span>
        </button>
      )}
      {onCopyUrl && (
        <button
          className="copy-url-btn"
          onClick={(e) => {
            e.stopPropagation();
            onCopyUrl();
          }}
          title="Copy stream URL"
          aria-label="Copy stream URL"
        >
          <span className="material-icons" aria-hidden="true">content_copy</span>
        </button>
      )}
      {isEditMode && (
        <button
          className="remove-stream-btn"
          onClick={(e) => {
            e.stopPropagation();
            onRemove(stream.id);
          }}
          title="Remove stream"
          aria-label="Remove stream"
        >
          <span className="material-icons" aria-hidden="true">remove_circle</span>
        </button>
      )}
      </div>
    </div>
  );
});

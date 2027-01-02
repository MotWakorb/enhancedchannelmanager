/**
 * HiddenChannelBadge (beads enhancedchannelmanager-7kawe, -vw2e3).
 *
 * Marks a channel hidden in Dispatcharr (`hidden_from_output`): Dispatcharr
 * leaves it out of its M3U, EPG, HDHR and XC output, but the channel still
 * exists, keeps its number and is managed here. An icon AND the visible words
 * "Hidden in Dispatcharr", never colour or icon alone; the words also keep it
 * apart from ECM's own hidden channel groups. Renders nothing unless `hidden`
 * is true.
 *
 * vw2e3: when ECM hid the channel itself (every stream failed its probe) the
 * badge adds the words "auto-hidden by ECM" and the reason. ECM shows such a
 * channel again when one of its streams probes healthy; a channel without
 * those words was hidden by hand and ECM never shows it.
 */
import { useAutoHiddenChannel } from '../hooks/useAutoHiddenChannels';
import './HiddenChannelBadge.css';

export const HIDDEN_CHANNEL_BADGE_TITLE =
  'Hidden in Dispatcharr: left out of its M3U, EPG, HDHR and XC output. '
  + 'The channel keeps its number.';

export interface HiddenChannelBadgeProps {
  /** The channel's `hidden_from_output`. The badge renders only when true. */
  hidden?: boolean;
  /** The channel's id, to say whether ECM auto-hid it. */
  channelId?: number;
  className?: string;
}

function autoHiddenTitle(reason: string): string {
  return `${HIDDEN_CHANNEL_BADGE_TITLE} ECM auto-hid it because every stream failed its probe: `
    + `${reason}. ECM shows it again when one of its streams probes healthy.`;
}

export function HiddenChannelBadge({ hidden, channelId, className }: HiddenChannelBadgeProps) {
  const autoHide = useAutoHiddenChannel(channelId, hidden === true);
  if (hidden !== true) return null;
  const isAuto = autoHide !== undefined && autoHide.state !== 'operator_shown';
  const classes = ['hidden-channel-badge', isAuto ? 'hidden-channel-badge--auto' : null, className]
    .filter(Boolean).join(' ');
  return (
    <span className={classes} title={isAuto ? autoHiddenTitle(autoHide.reason) : HIDDEN_CHANNEL_BADGE_TITLE}>
      <span className="material-icons hidden-channel-badge__icon" aria-hidden="true">visibility_off</span>
      <span className="hidden-channel-badge__text">Hidden in Dispatcharr</span>
      {isAuto && <span className="hidden-channel-badge__auto">auto-hidden by ECM</span>}
    </span>
  );
}

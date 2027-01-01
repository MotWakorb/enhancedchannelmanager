/**
 * HiddenChannelBadge (bead enhancedchannelmanager-7kawe).
 *
 * Marks a channel the operator hid in Dispatcharr (`hidden_from_output`):
 * Dispatcharr leaves it out of its M3U, EPG, HDHR and XC output, but the
 * channel still exists, keeps its number and is managed here. An icon AND the
 * visible words "Hidden in Dispatcharr", never colour or icon alone; the words
 * also keep it apart from ECM's own hidden channel groups. Renders nothing
 * unless `hidden` is true.
 */
import './HiddenChannelBadge.css';

export const HIDDEN_CHANNEL_BADGE_TITLE =
  'Hidden in Dispatcharr: left out of its M3U, EPG, HDHR and XC output. '
  + 'The channel keeps its number.';

export interface HiddenChannelBadgeProps {
  /** The channel's `hidden_from_output`. The badge renders only when true. */
  hidden?: boolean;
  className?: string;
}

export function HiddenChannelBadge({ hidden, className }: HiddenChannelBadgeProps) {
  if (hidden !== true) return null;
  const classes = ['hidden-channel-badge', className].filter(Boolean).join(' ');
  return (
    <span className={classes} title={HIDDEN_CHANNEL_BADGE_TITLE}>
      <span className="material-icons hidden-channel-badge__icon" aria-hidden="true">visibility_off</span>
      <span className="hidden-channel-badge__text">Hidden in Dispatcharr</span>
    </span>
  );
}

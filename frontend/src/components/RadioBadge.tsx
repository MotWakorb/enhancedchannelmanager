/**
 * RadioBadge (bead enhancedchannelmanager-svpj0).
 *
 * Marks a radio (audio-only) channel or stream in the lists: an icon AND a
 * visible "Radio" text label, never colour or icon alone. Renders nothing
 * unless `isRadio` is true.
 */
import './RadioBadge.css';

export interface RadioBadgeProps {
  /** The resolved radio flag. The badge renders only when this is true. */
  isRadio?: boolean;
  /** Tooltip / accessible label override. */
  title?: string;
  className?: string;
}

export function RadioBadge({ isRadio, title, className }: RadioBadgeProps) {
  if (isRadio !== true) return null;
  const label = title ?? 'Radio (audio only)';
  const classes = ['radio-badge', className].filter(Boolean).join(' ');
  return (
    <span className={classes} title={label} aria-label={label} role="img">
      <span className="material-icons radio-badge__icon" aria-hidden="true">radio</span>
      <span className="radio-badge__text" aria-hidden="true">Radio</span>
    </span>
  );
}

/**
 * The radio flag on channels and streams (bead enhancedchannelmanager-svpj0).
 *
 * Dispatcharr 0.32+ carries `is_radio` on streams and channels, an
 * `override.is_radio` on a channel it auto-created, and a read-only
 * `effective_is_radio`. Its M3U output writes `radio="true"` for a channel
 * whose effective value is true. Older Dispatcharr versions carry none of
 * these fields, so their absence is read as "this Dispatcharr cannot do it".
 */
import type { Channel, Stream } from '../types';

/** The radio flag the operator sees: Dispatcharr's resolved value. */
export function channelIsRadio(channel: Pick<Channel, 'is_radio' | 'effective_is_radio' | 'override'>): boolean {
  if (typeof channel.effective_is_radio === 'boolean') return channel.effective_is_radio;
  const override = channel.override?.is_radio;
  if (typeof override === 'boolean') return override;
  return channel.is_radio === true;
}

export const RADIO_UNSUPPORTED_REASON =
  'This Dispatcharr does not report a radio flag. Marking channels and streams as radio needs Dispatcharr 0.32 or later.';

export const PROVIDER_STREAM_RADIO_REASON =
  'This stream comes from an M3U provider. Dispatcharr sets its radio flag from the provider on every M3U refresh, so a change here would not last. Mark the channel as radio instead, or use a custom stream.';

/** Why the channel's radio flag cannot be changed, or null when it can. */
export function channelRadioDisabledReason(channel: Partial<Channel>): string | null {
  if (!('is_radio' in channel) && !('effective_is_radio' in channel)) return RADIO_UNSUPPORTED_REASON;
  return null;
}

/** Why a stream's radio flag cannot be changed here, or null when it can. */
export function streamRadioDisabledReason(
  stream: Pick<Stream, 'is_custom'> & { is_radio?: boolean },
  options: { isAdmin: boolean; isEditMode: boolean },
): string | null {
  if (typeof stream.is_radio !== 'boolean') return RADIO_UNSUPPORTED_REASON;
  if (!stream.is_custom) return PROVIDER_STREAM_RADIO_REASON;
  if (!options.isAdmin) return 'Only an administrator can change a stream\'s radio flag.';
  if (options.isEditMode) {
    return 'A stream\'s radio flag is saved at once, not staged. Leave Edit Mode to change it.';
  }
  return null;
}

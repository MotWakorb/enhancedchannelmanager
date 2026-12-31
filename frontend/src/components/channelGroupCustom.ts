/**
 * Custom channel groups in the Channel Manager (bead enhancedchannelmanager-7bn6e).
 *
 * Dispatcharr 0.33+ marks a group custom so its provider cleanup never removes
 * it: an M3U refresh keeps the group even when it is empty or no provider sends
 * it any more. Every group a channel is saved into is already custom, so the
 * badge appears on most groups. Policy: the badge and the menu describe that
 * effect, not the flag. It is a different thing from ECM's own
 * "manual group" (a group no M3U provider is associated with), which keeps its
 * existing meaning; this module adds no second "manual" concept.
 */
import type { Channel, ChannelGroup, DispatcharrFeatureSupport } from '../types';

/** The badge, worded by effect. */
export const CUSTOM_GROUP_BADGE = 'Kept on M3U refresh';

export const CUSTOM_GROUP_BADGE_TITLE =
  'Dispatcharr keeps this group on every M3U refresh, even when it is empty ' +
  'or no provider sends it any more.';

/** How many blocking channels the disabled Release item names. */
export const RELEASE_NAMED_CHANNELS_CAP = 10;

export interface CustomGroupAction {
  kind: 'claim' | 'release';
  label: string;
  /** Null when the action can run; otherwise why it cannot, shown with it. */
  disabledReason: string | null;
}

/** Why a populated group cannot be released, naming its channels (capped). */
export function releaseBlockedReason(groupName: string, channels: Channel[]): string | null {
  if (channels.length === 0) return null;
  const shown = channels.slice(0, RELEASE_NAMED_CHANNELS_CAP).map((c) => `'${c.name}'`);
  const more = channels.length - shown.length;
  const noun = channels.length === 1 ? 'channel' : 'channels';
  return (
    `Only an empty group can be released. '${groupName}' still has ` +
    `${channels.length} ${noun}: ${shown.join(', ')}${more > 0 ? ` and ${more} more` : ''}.`
  );
}

/**
 * The claim or release item a group's menu offers, or null for none.
 *
 * `support` is null while ECM could not read whether Dispatcharr can do it;
 * the item is then shown disabled with that reason, never hidden.
 */
export function customGroupAction(
  group: ChannelGroup,
  channels: Channel[],
  support: DispatcharrFeatureSupport | null,
): CustomGroupAction {
  const unsupported = support === null
    ? 'ECM could not check whether this Dispatcharr can keep groups on M3U refresh.'
    : support.supported ? null : support.reason ?? 'This Dispatcharr cannot keep groups on M3U refresh.';
  if (group.is_custom === true) {
    // ECM's own staged channels, and Dispatcharr's count of the group's
    // channels: either one being non-empty means a release would be refused.
    const blocked = releaseBlockedReason(group.name, channels)
      ?? (group.channel_count > 0
        ? `Only an empty group can be released. Dispatcharr counts ${group.channel_count} channel(s) in '${group.name}'.`
        : null);
    return { kind: 'release', label: 'Release (stop keeping on M3U refresh)', disabledReason: unsupported ?? blocked };
  }
  return { kind: 'claim', label: 'Keep on M3U refresh', disabledReason: unsupported };
}

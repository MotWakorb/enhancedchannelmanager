import type { Channel } from '../types';

export interface MissingStreamsWarning {
  /** Channels without streams that the warning counts. */
  count: number;
  /** Groups the expand action opens. */
  groupIds: Set<number>;
  /** Whether the Ungrouped bucket holds a counted channel. */
  hasUngrouped: boolean;
}

/**
 * The Channels pane's "channels without streams" warning (bead r8wd3).
 *
 * Channels in an excluded group are meant to sit without streams, so they
 * neither count nor get their group expanded. Channels with no group are not
 * in any group, so they always count.
 */
export function computeMissingStreamsWarning(
  channels: Pick<Channel, 'streams' | 'channel_group_id'>[],
  excludedGroupIds: ReadonlySet<number>,
): MissingStreamsWarning {
  const groupIds = new Set<number>();
  let count = 0;
  let hasUngrouped = false;
  for (const ch of channels) {
    if (ch.streams.length !== 0) continue;
    if (ch.channel_group_id === null) {
      hasUngrouped = true;
    } else if (excludedGroupIds.has(ch.channel_group_id)) {
      continue;
    } else {
      groupIds.add(ch.channel_group_id);
    }
    count += 1;
  }
  return { count, groupIds, hasUngrouped };
}

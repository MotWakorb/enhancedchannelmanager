/**
 * The channel-number updates the Reorder Group dialog stages when the operator
 * asks for the group to be renumbered (bead `enhancedchannelmanager-v3wr1`,
 * defect 1).
 *
 * Reorder Group was the ONE channel-number staging path that ignored the
 * `auto_rename_channel_number` setting, so an operator who reordered a group
 * ended up with numbers and names out of step, silently and only on this
 * route. The rename here is the same `computeAutoRename` every sibling path
 * applies, so the Apply dialog's rename preview (`deriveAutomaticRenames`)
 * reports it with no change of its own.
 *
 * Lifted out of `ChannelsPane`'s `handleGroupReorderConfirm` so it can be
 * tested: the dialog is reachable only by completing a @dnd-kit group drag,
 * which jsdom cannot drive (see `ChannelsPane.groupReorderCopy.test.tsx`).
 *
 * Tests: `groupReorderRenumber.test.ts`.
 */
import type { Channel } from '../types';
import { computeAutoRename } from './channelRename';

/** One update the dialog stages, with the description the undo stack shows. */
export interface GroupRenumberUpdate {
  channelId: number;
  updates: Partial<Pick<Channel, 'channel_number' | 'name'>>;
  description: string;
}

/**
 * Number `channels` consecutively from `startingNumber`, in their current
 * channel-number order, skipping any channel already on its new number, and
 * rewriting a number carried in a channel's name when `autoRenameChannelNumber`
 * is on.
 */
export function groupRenumberUpdates(
  channels: readonly Channel[],
  startingNumber: number,
  autoRenameChannelNumber: boolean,
): GroupRenumberUpdate[] {
  const sorted = [...channels].sort((a, b) => (a.channel_number ?? 0) - (b.channel_number ?? 0));
  const staged: GroupRenumberUpdate[] = [];
  sorted.forEach((channel, index) => {
    const newNumber = startingNumber + index;
    if (channel.channel_number === newNumber) return;
    const newName = autoRenameChannelNumber
      ? computeAutoRename(channel.name, channel.channel_number, newNumber)
      : undefined;
    staged.push(newName
      ? {
          channelId: channel.id,
          updates: { channel_number: newNumber, name: newName },
          description: `Renumber "${channel.name}" → "${newName}" to ${newNumber}`,
        }
      : {
          channelId: channel.id,
          updates: { channel_number: newNumber },
          description: `Renumber "${channel.name}" to ${newNumber}`,
        });
  });
  return staged;
}

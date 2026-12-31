/**
 * Channel group order in the Channel Manager (bead enhancedchannelmanager-cajrr).
 *
 * Policy: every group drag saves Dispatcharr's `sort_order`
 * (the category order IPTV apps show), and ECM lists groups in that order.
 * Groups without a rank follow, by their lowest channel number, then id: the
 * same order Dispatcharr's own category list uses.
 *
 * The pane sends the groups it shows in their new order; the backend places
 * them into the slots they hold in Dispatcharr's complete order, so hidden and
 * empty groups keep their places and the complete list is always sent.
 */
import type { ChannelGroup } from '../types';

/** Pane order: rank first (unranked last), then lowest channel number, then id. */
export function compareGroupsForPane(
  a: ChannelGroup,
  b: ChannelGroup,
  lowestNumber: (group: ChannelGroup) => number | null,
): number {
  const ra = typeof a.sort_order === 'number' ? a.sort_order : null;
  const rb = typeof b.sort_order === 'number' ? b.sort_order : null;
  if (ra !== rb) {
    if (ra === null) return 1;
    if (rb === null) return -1;
    return ra - rb;
  }
  const na = lowestNumber(a);
  const nb = lowestNumber(b);
  if (na !== nb) {
    if (na === null) return 1;
    if (nb === null) return -1;
    return na - nb;
  }
  return a.id - b.id;
}

/** `order` with `groupId` moved one place up (-1) or down (+1); unchanged at an end. */
export function moveGroupInOrder(order: number[], groupId: number, delta: -1 | 1): number[] {
  const from = order.indexOf(groupId);
  const to = from + delta;
  if (from === -1 || to < 0 || to >= order.length) return order;
  const next = [...order];
  next.splice(from, 1);
  next.splice(to, 0, groupId);
  return next;
}

import type { Channel, ChannelSnapshot } from '../types';

/**
 * Helper to create a snapshot from a channel.
 * Used by edit mode and change history to capture channel state.
 */
export function createSnapshot(channel: Channel): ChannelSnapshot {
  return {
    id: channel.id,
    channel_number: channel.channel_number,
    name: channel.name,
    channel_group_id: channel.channel_group_id,
    streams: [...channel.streams],
  };
}

/**
 * A snapshot for the undo history: {@link createSnapshot} plus the Edit
 * Channel modal's other fields, so an entry that changed them can put them
 * back (bead enhancedchannelmanager-96o1z).
 */
export function createHistorySnapshot(channel: Channel): ChannelSnapshot {
  return {
    ...createSnapshot(channel),
    logo_id: channel.logo_id ?? null,
    tvg_id: channel.tvg_id ?? null,
    tvc_guide_stationid: channel.tvc_guide_stationid ?? null,
    epg_data_id: channel.epg_data_id ?? null,
    stream_profile_id: channel.stream_profile_id ?? null,
  };
}

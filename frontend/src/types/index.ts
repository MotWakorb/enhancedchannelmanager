export interface Channel {
  id: number;
  channel_number: number | null;
  name: string;
  channel_group_id: number | null;
  tvg_id: string | null;
  tvc_guide_stationid: string | null;
  epg_data_id: number | null;
  streams: number[];
  stream_profile_id: number | null;
  uuid: string;
  logo_id: number | null;
  auto_created: boolean;
  auto_created_by: number | null;
  auto_created_by_name: string | null;
  // Dispatcharr catch-up (timeshift) fields (bead enhancedchannelmanager-sy1sz).
  // Passed through verbatim by /api/channels. `is_catchup` is the authoritative
  // "catch-up supported" flag; `catchup_days` is the archive depth (channel-level
  // = max across the channel's streams). Never infer support from catchup_days —
  // the flag wins (a channel can have days:0 but is_catchup:true).
  is_catchup?: boolean;
  catchup_days?: number;
  // Dispatcharr 0.32+ radio flag (bead enhancedchannelmanager-svpj0). `is_radio`
  // is the channel's own value (an M3U refresh resets it on a channel
  // Dispatcharr auto-created); `override.is_radio` is the user override that
  // wins over it; `effective_is_radio` is Dispatcharr's resolved value, read
  // only. Absent on an older Dispatcharr. Use `channelIsRadio()` to read it.
  is_radio?: boolean;
  effective_is_radio?: boolean;
  override?: { is_radio?: boolean | null; [field: string]: unknown } | null;
  // Dispatcharr 0.25+ (bead enhancedchannelmanager-7kawe): true when the
  // channel is hidden from Dispatcharr's downstream output (M3U, EPG, HDHR,
  // XC). ECM lists hidden channels (it sends visibility_filter=all) and marks
  // them; the channel keeps its number. Absent on an older Dispatcharr.
  hidden_from_output?: boolean;
  // Client-side only: temporary logo URL for staged channels before commit
  _stagedLogoUrl?: string;
}

export interface MergeChannelsRequest {
  source_channel_ids: number[];
  target_name: string;
  target_channel_number?: number | null;
  target_channel_group_id?: number | null;
  target_logo_id?: number | null;
  target_tvg_id?: string | null;
  target_epg_data_id?: number | null;
  target_stream_profile_id?: number | null;
}

export type SortMode = 'smart' | 'resolution' | 'bitrate' | 'framerate' | 'video_codec' | 'm3u_priority' | 'audio_channels' | 'custom_streams' | 'catchup';

export type EPGSourceType = 'xmltv' | 'schedules_direct' | 'dummy';
export type EPGSourceStatus = 'idle' | 'fetching' | 'parsing' | 'error' | 'success' | 'disabled';

// Custom properties for Dummy EPG sources
export interface DummyEPGCustomProperties {
  // Pattern Configuration
  name_source?: 'channel' | 'stream';       // What to parse (channel name or stream name)
  stream_index?: number;                     // Which stream (1-based) if name_source is 'stream'
  title_pattern?: string;                    // Regex with named groups to extract info
  time_pattern?: string;                     // Optional time extraction regex
  date_pattern?: string;                     // Optional date extraction regex

  // Output Templates
  title_template?: string;                   // Format EPG title using extracted groups
  description_template?: string;             // Format EPG description

  // Upcoming/Ended Templates
  upcoming_title_template?: string;          // Title for programs before event starts
  upcoming_description_template?: string;    // Description before event
  ended_title_template?: string;             // Title for programs after event ends
  ended_description_template?: string;       // Description after event

  // Fallback Templates (when patterns don't match)
  fallback_title_template?: string;
  fallback_description_template?: string;

  // EPG Settings
  event_timezone?: string;                   // Timezone of event times (e.g., "US/Eastern")
  output_timezone?: string;                  // Optional different display timezone
  program_duration?: number;                 // Minutes (default 180)
  categories?: string;                       // Comma-separated categories
  channel_logo_url?: string;                 // URL template with placeholders
  program_poster_url?: string;               // URL template for program icons
  include_date_tag?: boolean;                // Add <date> tag to EPG output
  include_live_tag?: boolean;                // Mark programs as live content
  include_new_tag?: boolean;                 // Mark programs as new content

}

// Custom properties for Schedules Direct EPG sources.
// Persisted into the source's custom_properties bag (mirrors Dispatcharr).
export interface SDCustomProperties {
  logo_style?: 'dark' | 'white' | 'gray' | 'light';   // Station logo variant (default 'dark')
  poster_style?: string;                               // Program poster style (default 'sd_recommended')
  auto_apply_epg_logos?: boolean;                      // Auto-apply SD station logos to channels
  fetch_posters?: boolean;                             // Pull program poster art (costs extra SD requests)
  // Read-only SD rate-limit state surfaced by the sd-lineups GET.
  sd_changes_remaining?: number;
  sd_changes_reset_at?: string | null;
}

export interface EPGSource {
  id: number;
  name: string;
  source_type: EPGSourceType;
  url: string | null;
  api_key: string | null;
  username: string | null;   // Schedules Direct account username (SD only; password is write-only)
  is_active: boolean;
  file_path: string | null;
  refresh_interval: number;
  priority: number;
  status: EPGSourceStatus;
  last_message: string | null;
  created_at: string;
  updated_at: string | null;
  custom_properties: DummyEPGCustomProperties | SDCustomProperties | Record<string, unknown> | null;
  epg_data_count: string;
}

// One Schedules Direct lineup, either active on the account or a search result.
export interface SDLineup {
  lineup: string;           // Lineup id, e.g. "USA-NJ29486-X"
  name?: string;
  transport?: string;       // e.g. "Cable", "Antenna", "Satellite"
  location?: string;
  headend?: string;
}

export interface SDLineupsResponse {
  lineups: SDLineup[];
  max_lineups?: number;
  changes_remaining?: number;
  changes_reset_at?: string | null;
}

export interface EPGData {
  id: number;
  tvg_id: string;
  name: string;
  icon_url: string | null;
  epg_source: number;
}

export interface EPGProgram {
  id: number;
  start_time: string;
  end_time: string;
  title: string;
  sub_title?: string | null;
  description?: string | null;
  tvg_id?: string | null;
  channel_uuid?: string | null;  // Used by dummy EPG sources to match via channel UUID
  // Dispatcharr may also return these alternate field names
  start?: string;  // Alternate for start_time
  stop?: string;   // Alternate for end_time
}

export interface StreamProfile {
  id: number;
  name: string;
  command: string;
  parameters: string;
  is_active: boolean;
  locked: boolean;
}

// Channel Profile - for creating separate M3U playlists per user
export interface ChannelProfile {
  id: number;
  name: string;
  channels: number[]; // channel IDs enabled for this profile (read-only from API)
}

export interface ChannelGroup {
  id: number;
  name: string;
  channel_count: number;
  is_auto_sync?: boolean;
  /**
   * Dispatcharr 0.33+: the group is custom, so an M3U refresh never removes it
   * (bead 7bn6e). ECM labels it by that effect, "Kept on M3U refresh". Absent
   * on older Dispatcharr.
   */
  is_custom?: boolean;
  /**
   * Dispatcharr 0.35+: the group's rank in the category order IPTV apps show
   * (bead cajrr); null when unranked. Read-only upstream.
   */
  sort_order?: number | null;
  /** Dispatcharr 0.35+: the lowest visible channel number in the group. */
  min_channel_number?: number | null;
}

/** Whether the connected Dispatcharr has a feature, and why not (bead 2qhk4 shape). */
export interface DispatcharrFeatureSupport {
  supported: boolean;
  reason: string | null;
  dispatcharr_version: string | null;
  min_dispatcharr_version: string;
}

/** GET /api/channel-groups/capabilities (beads 7bn6e, cajrr). */
export interface ChannelGroupCapabilities {
  custom_groups: DispatcharrFeatureSupport;
  group_order?: DispatcharrFeatureSupport;
}

export interface Stream {
  id: number;
  name: string;
  url: string | null;
  m3u_account: number | null;
  logo_url: string | null;
  tvg_id: string | null;
  channel_group: number | null;
  channel_group_name: string | null;
  is_custom: boolean;
  custom_properties?: Record<string, unknown> | null;  // Extra M3U attributes like tvc-guide-stationid
  // Dispatcharr stale-stream flags (bead enhancedchannelmanager-po78p / GH
  // #696) — passed through verbatim by /api/channels/{id}/streams and
  // /api/streams/by-ids. `is_stale` is truthy when Dispatcharr's own M3U
  // refresh no longer re-matched this stream in the source playlist.
  is_stale?: boolean;
  last_seen?: string | null;
  // Dispatcharr catch-up (timeshift) fields (bead enhancedchannelmanager-sy1sz).
  // Passed through verbatim by /api/channels/{id}/streams and /api/streams/by-ids.
  // `is_catchup` is the authoritative "catch-up supported" flag; `catchup_days`
  // is the archive depth in days. Never infer support from catchup_days — the
  // flag wins (a stream can have days:0 but is_catchup:true).
  is_catchup?: boolean;
  catchup_days?: number;
  // Dispatcharr 0.32+ radio flag (bead enhancedchannelmanager-svpj0). Absent on
  // an older Dispatcharr. Only a custom stream's flag can be changed: a
  // provider stream's is reset from the provider on every M3U refresh.
  is_radio?: boolean;
}

// Response shape for GET /api/streams/stale-ids — the cached, paged-scan
// set of Dispatcharr-stale stream ids used as the single source of truth
// for stale-stream decoration across the Channels/Streams panes (bead
// enhancedchannelmanager-po78p / GH #696).
export interface StaleStreamIdsResponse {
  stale_stream_ids: number[];
  last_seen: Record<string, string | null>;
  count: number;
}

// Stream group with count (returned by /api/stream-groups)
export interface StreamGroupInfo {
  name: string;
  count: number;
}

// Stream probe statistics - metadata gathered via ffprobe
export interface StreamStats {
  stream_id: number;
  stream_name: string | null;
  resolution: string | null;       // e.g., "1920x1080"
  fps: string | null;              // e.g., "29.97"
  video_codec: string | null;      // e.g., "h264", "hevc"
  audio_codec: string | null;      // e.g., "aac", "ac3"
  audio_channels: number | null;   // e.g., 2, 6
  stream_type: string | null;      // e.g., "HLS", "MPEG-TS"
  bitrate: number | null;          // bits per second (overall stream)
  video_bitrate: number | null;    // bits per second (video stream only)
  // 'error': ECM-side probe error (ECM URL policy, Dispatcharr read, resdet);
  // never a strike and not a stream failure (q7yir).
  probe_status: 'success' | 'failed' | 'pending' | 'timeout' | 'error';
  error_message: string | null;
  last_probed: string | null;      // ISO timestamp
  created_at: string;
  consecutive_failures: number;    // Strike rule: consecutive probe failures
  is_black_screen: boolean;        // Black screen detected during probe
  is_low_fps: boolean;             // Low FPS detected during probe (< 20 FPS)
  is_low_bitrate?: boolean;
  is_unstable?: boolean | null;
  is_stalled?: boolean;            // GH-1056: the probe's bitrate sample stalled
}

export interface StreamStatsSummary {
  total: number;
  success: number;
  failed: number;
  timeout: number;
  pending: number;
  error?: number;                  // ECM-side probe errors (q7yir); older servers omit it
}

export interface BulkProbeResult {
  probed: number;
  results: StreamStats[];
}

// M3U Account types
export type M3UAccountType = 'STD' | 'XC';
export type M3UAccountStatus = 'idle' | 'fetching' | 'parsing' | 'error' | 'success' | 'pending_setup' | 'disabled';

export interface M3UAccountProfile {
  id: number;
  name: string;
  max_streams: number;
  is_active: boolean;
  is_default?: boolean;
  search_pattern?: string;
  replace_pattern?: string;
  expire_date: string | null;
  status: string;
  custom_properties?: Record<string, unknown> | null;
}

// Auto-sync custom properties for channel groups
// Field names must match Dispatcharr's expected fields in custom_properties
export interface AutoSyncCustomProperties {
  custom_epg_id?: string | null;            // Force EPG Source ID (Dispatcharr field name)
  group_override?: number | null;           // Override Channel Group ID
  name_regex_pattern?: string;              // Find pattern (regex)
  name_replace_pattern?: string;            // Replace pattern
  name_match_regex?: string;                // Channel name filter regex (Dispatcharr field name)
  channel_profile_ids?: number[];           // Channel Profile IDs (canonical INTEGER type — Dispatcharr profile ids)
  channel_sort_order?: 'provider' | 'name' | 'tvg_id' | 'updated_at' | null; // Sort field
  channel_sort_reverse?: boolean;           // Reverse sort order
  stream_profile_id?: number | null;        // Stream Profile ID
  custom_logo_id?: number | null;           // Custom Logo ID
  // Dispatcharr keeps adding keys its sync consumes (v0.27.2:
  // channel_numbering_mode, channel_numbering_fallback,
  // name_match_exclude_regex, force_dummy_epg, ...). Its group-settings
  // upsert replaces custom_properties wholesale, so unknown keys MUST be
  // carried through verbatim on every save — never rebuild this object
  // from the known keys above (bead enhancedchannelmanager-igqcy).
  [key: string]: unknown;
}

export interface ChannelGroupM3UAccount {
  id: number;
  channel_group: number;
  channel_group_name: string;
  enabled: boolean;
  enabled_vod: boolean;
  enabled_series: boolean;
  auto_channel_sync: boolean;
  auto_sync_channel_start: number | null;
  // Added in Dispatcharr v0.25.0; optional so payloads from older
  // Dispatcharr versions (key absent) still typecheck.
  auto_sync_channel_end?: number | null;
  custom_properties: AutoSyncCustomProperties | null;
}

export interface M3UAccount {
  id: number;
  name: string;
  // Shown without its credential parts, which read ***REDACTED*** (bead
  // 5ke10). Sent back unchanged on save, it keeps the stored URL.
  server_url: string | null;
  // Whether server_url as shown differs from the stored URL.
  server_url_redacted?: boolean;
  file_path: string | null;
  server_group: number | null;
  max_streams: number;
  is_active: boolean;
  created_at: string;
  updated_at: string | null;
  user_agent: number | null;
  profiles: M3UAccountProfile[];
  locked: boolean;
  channel_groups: ChannelGroupM3UAccount[];
  refresh_interval: number;
  custom_properties: Record<string, unknown> | null;
  account_type: M3UAccountType;
  // Null for a caller that is not a human admin (bead nqob0).
  username: string | null;
  // Whether a password is stored. The read never returns the password itself
  // (bead nqob0); a write that leaves it out keeps the stored one.
  password_configured: boolean;
  stale_stream_days: number;
  priority: number;
  status: M3UAccountStatus;
  last_message: string | null;
  enable_vod: boolean;
  auto_enable_new_groups_live: boolean;
  auto_enable_new_groups_vod: boolean;
  auto_enable_new_groups_series: boolean;
  // Which fields identify this account's streams, comma-separated (bead
  // p85z2, Dispatcharr 0.33+); null when it uses Dispatcharr's global default.
  // Absent on older Dispatcharr.
  hash_key?: string | null;
}

export interface M3UAccountCreateRequest {
  name: string;
  server_url?: string | null;
  file_path?: string | null;
  server_group?: number | null;
  max_streams?: number;
  is_active?: boolean;
  refresh_interval?: number;
  account_type: M3UAccountType;
  username?: string | null;
  password?: string | null;
  stale_stream_days?: number;
  enable_vod?: boolean;
  auto_enable_new_groups_live?: boolean;
  auto_enable_new_groups_vod?: boolean;
  auto_enable_new_groups_series?: boolean;
}

export interface M3UFilter {
  id: number;
  m3u_account: number;
  filter_type: 'group' | 'name' | 'url';
  regex_pattern: string;
  exclude: boolean;
  order: number;
}

export interface M3UFilterCreateRequest {
  filter_type: 'group' | 'name' | 'url';
  regex_pattern: string;
  exclude: boolean;
  order?: number;
}

export interface ServerGroup {
  id: number;
  name: string;
}

export interface M3UGroupSetting {
  channel_group: number;
  enabled: boolean;
  auto_channel_sync: boolean;
  auto_sync_channel_start: number | null;
  m3u_account_id: number;
  m3u_account_name: string;
  custom_properties?: {
    group_override?: number;
    [key: string]: unknown;
  };
}

export interface ChannelListFilterSettings {
  showEmptyGroups: boolean;
  showNewlyCreatedGroups: boolean;
  showProviderGroups: boolean;
  showManualGroups: boolean;
  showAutoChannelGroups: boolean;
  filterMissingLogo?: boolean;
  filterMissingTvgId?: boolean;
  filterMissingEpgData?: boolean;
  filterMissingGracenote?: boolean;
  filterFailedStreams?: boolean;
  filterWorkingStreams?: boolean;
  filterUnprobedStreams?: boolean;
}

export interface Logo {
  id: number;
  name: string;
  url: string;
  cache_url: string;
  channel_count: number;
  is_used: boolean;
}

export interface PaginatedResponse<T> {
  count: number;
  next: string | null;
  previous: string | null;
  results: T[];
}

// Re-export history types
export * from './history';

// Re-export edit mode types
export * from './editMode';

// Re-export journal types
export * from './journal';

// =============================================================================
// Stats & Monitoring Types
// =============================================================================

// Multi-viewer attribution (bd-r5f0c.9 / W9). Each entry represents one
// upstream user observed in a media-server session that corresponds to an
// ECM stream. The ``user_id`` may be null when the resolver doesn't surface
// a stable server-side identifier (e.g. Plex today).
export interface Viewer {
  user_id: string | null;
  user_name: string;
  // bd-7ncci: the REAL requesting-device IP the media server reported for
  // this viewer's session (Emby/Jellyfin RemoteEndPoint / Plex
  // Player@address, normalized to a bare IP). Null when the source did not
  // expose it. Distinct from the StreamClient's Dispatcharr-observed
  // ip_address — this is the device behind the media server.
  client_ip?: string | null;
}

// Attribution source for a given client or channel. Drives badge icon +
// label in <AttributionBadge>. Null = no source resolved.
export type AttributionSource = 'emby' | 'plex' | 'jellyfin' | 'dispatcharr' | null;

// Client connection info for an active stream
export interface StreamClient {
  client_id: string;
  ip_address: string;
  user_agent: string;
  connected_at: string;
  last_active: string;
  connection_duration?: string;
  bytes_sent?: number;
  avg_rate_KBps?: number;
  current_rate_KBps?: number;
  user_id?: string;
  username?: string;
  /** Legacy singular attribution (back-compat; most-recent viewer's name).
   * bd-5kbyf: Emby user resolved via cross-reference when this channel is
   * Emby-mediated. Null when Emby is disabled or no attribution matched. */
  emby_user_name?: string | null;
  // Plex/Jellyfin legacy singular (W4 / bd-r5f0c.4)
  plex_user_name?: string | null;
  jellyfin_user_name?: string | null;
  // Multi-viewer lists (W9 / bd-r5f0c.9). Null = no attribution from that source.
  emby_viewers?: Viewer[] | null;
  plex_viewers?: Viewer[] | null;
  jellyfin_viewers?: Viewer[] | null;
  // bd-7ncci: the REAL requesting-device IP the media server reported for an
  // attributed connection (source-agnostic). ``client_ip`` is the single
  // attributed viewer's device IP; ``client_ips`` is the distinct set for a
  // server-proxy or Option-B rollup connection. Blank/empty for an
  // unattributed (or direct-XC) connection. Distinct from ``ip_address``
  // (the Dispatcharr connection IP ECM observes).
  client_ip?: string | null;
  client_ips?: string[];
  // Most-recent viewer's attribution source (drives badge selection)
  attribution_source?: AttributionSource;
}

// Active channel stats from /proxy/ts/status
// Note: Fields match what Dispatcharr actually returns
export interface ChannelStats {
  channel_id: number | string;  // UUID string from Dispatcharr
  channel_name?: string;
  channel_number?: number;

  // State & timing
  state?: string;
  uptime?: string | number;  // Can be number (seconds) or string
  started_at?: string;
  state_duration?: string;

  // Clients
  client_count: number;
  clients?: StreamClient[];

  // Bitrate & bandwidth (Dispatcharr provides avg_bitrate and avg_bitrate_kbps)
  avg_bitrate?: string;         // e.g., "4.40 Mbps"
  avg_bitrate_kbps?: number;    // e.g., 4403.08

  // Speed & performance
  ffmpeg_speed?: number | string;  // Can be number (1.02) or string ("1.02x")
  ffmpeg_fps?: number;
  actual_fps?: number;
  source_fps?: number;  // This is what Dispatcharr returns

  // Buffer & data
  buffer_index?: number;
  total_bytes?: number;
  total_data?: string;

  // Stream quality
  video_codec?: string;
  audio_codec?: string;
  resolution?: string;
  audio_channels?: string | number;  // Can be "stereo", "5.1", or number
  stream_type?: string;  // e.g., "mpegts"

  // Stream source info (from Dispatcharr)
  stream_id?: number;
  stream_name?: string | null;
  m3u_profile_id?: number;
  m3u_profile_name?: string;
  stream_profile?: string;  // Stream profile ID as string
  url?: string;

  // Stream identity enrichment (bd-ox5q8): backend resolves the active
  // stream's M3U account id at request time so the Active Channels view
  // can render the ``[<provider>] - <stream_name>`` badge without an
  // additional /api round-trip per row. Null when the resolver could
  // not attribute the active stream to a provider.
  m3u_account_id?: number | null;

  // bd-gy5nd: backend-derived operator-visible provider label. The M3U
  // source ``name`` when the URL hostname matched a configured M3U
  // account, OR the bare URL hostname (e.g. ``"provider.example.invalid"``) when
  // no M3U account match exists. ``null`` only when the active URL
  // itself is absent/unparsable. The Stats Tab badge prefers this
  // string over the side-load ``m3uAccounts`` lookup so the PO sees
  // the actual upstream provider instead of "Unknown".
  provider_name?: string | null;
  // bd-gy5nd: bare URL hostname parsed from the active stream URL.
  // Populated whenever the URL is well-formed (independent of M3U
  // match). Mainly diagnostic — the operator-visible badge uses
  // ``provider_name`` (which already falls back to the hostname when
  // no M3U match exists).
  provider_hostname?: string | null;

  // Emby attribution enrichment (bd-fm23o, final bead of EPIC bd-2cenq):
  // backend calls the Emby resolver per-client at request time and
  // surfaces the matched viewer's Emby username here when at least one
  // client resolves. Null when Emby is disabled, no client came from
  // the configured Emby server IP, or no live Emby session matched the
  // stream name. bd-cat70 (v0.17.1-0057): the Active Channels card no
  // longer renders this in the channel header — the single-viewer name
  // is shown only in the per-client Connected Clients section (with
  // the AttributionBadge). The channel header shows the multi-viewer
  // "(N viewers)" rollup only when N > 1.
  emby_user_name?: string | null;
  // Plex / Jellyfin legacy singular (W4 / bd-r5f0c.4)
  plex_user_name?: string | null;
  jellyfin_user_name?: string | null;
  // Multi-viewer lists (W9 / bd-r5f0c.9). Null = no attribution from that source.
  emby_viewers?: Viewer[] | null;
  plex_viewers?: Viewer[] | null;
  jellyfin_viewers?: Viewer[] | null;
  // Most-recent viewer's attribution source (drives badge selection)
  attribution_source?: AttributionSource;
}

// Response from /proxy/ts/status
export interface ChannelStatsResponse {
  channels: ChannelStats[];
  count: number;
}

// System event types
export type SystemEventType =
  | 'channel_start'
  | 'channel_stop'
  | 'client_connect'
  | 'client_disconnect'
  | 'buffering'
  | 'stream_switch'
  | 'error';

// System event from /api/core/system-events/
export interface SystemEvent {
  id: number;
  event_type: SystemEventType | string;
  channel_id?: number;
  channel_name?: string;
  client_id?: string;
  ip_address?: string;
  // ECM-resolved streaming username for this event's client IP, joined from
  // UniqueClientConnection server-side (enhancedchannelmanager-2sfpt #2). Null
  // when no connection attributes the IP — the UI falls back to ip_address.
  username?: string | null;
  message?: string;
  details?: Record<string, unknown>;
  timestamp: string;
  created_at: string;
}

// Response from /api/stats/activity (proxied from /api/core/system-events/)
export interface SystemEventsResponse {
  events: SystemEvent[];
  count: number;
  total: number;
  offset: number;
  limit: number;
}

// Daily bandwidth record
export interface BandwidthDailyRecord {
  date: string;
  bytes_transferred: number;
  bytes_in: number;
  bytes_out: number;
  peak_channels: number;
  peak_clients: number;
  peak_bitrate_in: number;
  peak_bitrate_out: number;
}

// Response from /api/stats/bandwidth
export interface BandwidthSummary {
  // Legacy fields (backwards compatible)
  today: number;
  this_week: number;
  this_month: number;
  this_year: number;
  all_time: number;
  // Inbound/Outbound breakdown
  today_in: number;
  today_out: number;
  week_in: number;
  week_out: number;
  month_in: number;
  month_out: number;
  year_in: number;
  year_out: number;
  all_time_in: number;
  all_time_out: number;
  // Peak bitrates
  today_peak_bitrate_in: number;
  today_peak_bitrate_out: number;
  week_peak_bitrate_in: number;
  week_peak_bitrate_out: number;
  // Daily history for charts
  daily_history: BandwidthDailyRecord[];
}

// Channel watch statistics
export interface ChannelWatchStats {
  channel_id: number | string;  // Can be UUID string from Dispatcharr
  channel_name: string;
  watch_count: number;
  total_watch_seconds: number;
  last_watched: string | null;
}

// Sort mode for top watched channels
export type TopWatchedSortBy = 'views' | 'time';

// =============================================================================
// Tag Engine Types
// =============================================================================

// A tag group containing multiple tags
export interface TagGroup {
  id: number;
  name: string;
  description: string | null;
  is_builtin: boolean;
  tag_count?: number;  // Only included in list responses
  created_at: string;
  updated_at: string;
  tags?: Tag[];  // Only included when fetching single group
}

// An individual tag within a group
export interface Tag {
  id: number;
  group_id: number;
  value: string;
  case_sensitive: boolean;
  enabled: boolean;
  is_builtin: boolean;
}

// Request to create a tag group
export interface CreateTagGroupRequest {
  name: string;
  description?: string;
}

// Request to update a tag group
export interface UpdateTagGroupRequest {
  name?: string;
  description?: string;
}

// Request to add tags to a group
export interface AddTagsRequest {
  tags: string[];
  case_sensitive?: boolean;
}

// Response from adding tags
export interface AddTagsResponse {
  created: string[];
  skipped: string[];
  group_id: number;
}

// Request to update a tag
export interface UpdateTagRequest {
  enabled?: boolean;
  case_sensitive?: boolean;
}

// Request to test tags against text
export interface TestTagsRequest {
  text: string;
  group_id: number;
}

// Match result from testing tags
export interface TagMatch {
  tag_id: number;
  value: string;
  case_sensitive: boolean;
}

// Response from testing tags
export interface TestTagsResponse {
  text: string;
  group_id: number;
  group_name: string;
  matches: TagMatch[];
  match_count: number;
}

// =============================================================================
// Normalization Engine Types
// =============================================================================

// Condition types for normalization rules
export type NormalizationConditionType = 'always' | 'contains' | 'starts_with' | 'ends_with' | 'regex' | 'tag_group';

// Action types for normalization rules
export type NormalizationActionType = 'remove' | 'replace' | 'regex_replace' | 'strip_prefix' | 'strip_suffix' | 'normalize_prefix' | 'capitalize';

// Tag match position for tag_group conditions
export type TagMatchPosition = 'prefix' | 'suffix' | 'contains';

// Logic for combining multiple conditions
export type NormalizationConditionLogic = 'AND' | 'OR';

// A single condition in a compound condition rule
export interface NormalizationCondition {
  type: NormalizationConditionType;
  value: string;
  negate?: boolean;        // NOT logic - match when condition does NOT match
  case_sensitive?: boolean;
}

// A single normalization rule
export interface NormalizationRule {
  id: number;
  group_id: number;
  name: string;
  description: string | null;
  enabled: boolean;
  priority: number;
  // Legacy single condition fields (still supported)
  condition_type: NormalizationConditionType;
  condition_value: string | null;
  case_sensitive: boolean;
  // Tag group condition (for condition_type='tag_group')
  tag_group_id: number | null;
  tag_match_position: TagMatchPosition | null;
  // Require a strong delimiter (':', '-', '|', '/') adjacent to the matched
  // tag rather than a bare space (bd-0emgo.2). Keeps "NFL RedZone" intact while
  // "NFL: Buffalo Bills" still strips.
  require_delimiter: boolean;
  tag_group_name: string | null;  // Included in API response for display
  // Compound conditions (takes precedence if set)
  conditions: NormalizationCondition[] | null;
  condition_logic: NormalizationConditionLogic;
  // Action fields
  action_type: NormalizationActionType;
  action_value: string | null;
  // Else action (executed when condition doesn't match)
  else_action_type: NormalizationActionType | null;
  else_action_value: string | null;
  stop_processing: boolean;
  is_builtin: boolean;
  created_at: string;
  updated_at: string;
}

// A group of normalization rules
export interface NormalizationRuleGroup {
  id: number;
  name: string;
  description: string | null;
  enabled: boolean;
  priority: number;
  is_builtin: boolean;
  created_at: string;
  updated_at: string;
  rules?: NormalizationRule[];
}

// Request to create a rule group
export interface CreateRuleGroupRequest {
  name: string;
  description?: string;
  enabled?: boolean;
  priority?: number;
}

// Request to update a rule group
export interface UpdateRuleGroupRequest {
  name?: string;
  description?: string;
  enabled?: boolean;
  priority?: number;
}

// Request to create a rule
export interface CreateRuleRequest {
  group_id: number;
  name: string;
  description?: string;
  enabled?: boolean;
  priority?: number;
  // Legacy single condition (use this OR compound conditions)
  condition_type: NormalizationConditionType;
  condition_value?: string;
  case_sensitive?: boolean;
  // Tag group condition (for condition_type='tag_group')
  tag_group_id?: number;
  tag_match_position?: TagMatchPosition;
  require_delimiter?: boolean;
  // Compound conditions (takes precedence if set)
  conditions?: NormalizationCondition[];
  condition_logic?: NormalizationConditionLogic;
  // Action fields
  action_type: NormalizationActionType;
  action_value?: string;
  // Else action (executed when condition doesn't match)
  else_action_type?: NormalizationActionType;
  else_action_value?: string;
  stop_processing?: boolean;
}

// Request to update a rule
export interface UpdateRuleRequest {
  name?: string;
  description?: string;
  enabled?: boolean;
  priority?: number;
  // Legacy single condition
  condition_type?: NormalizationConditionType;
  condition_value?: string;
  case_sensitive?: boolean;
  // Tag group condition
  tag_group_id?: number | null;
  tag_match_position?: TagMatchPosition | null;
  require_delimiter?: boolean;
  // Compound conditions
  conditions?: NormalizationCondition[] | null;  // null to clear compound conditions
  condition_logic?: NormalizationConditionLogic;
  // Action fields
  action_type?: NormalizationActionType;
  action_value?: string;
  // Else action
  else_action_type?: NormalizationActionType | null;
  else_action_value?: string | null;
  stop_processing?: boolean;
}

// Request to test a single rule
export interface TestRuleRequest {
  text: string;
  // Legacy single condition (use this OR compound conditions)
  condition_type: NormalizationConditionType;
  condition_value: string;
  case_sensitive: boolean;
  stop_processing?: boolean;
  // Tag group condition
  tag_group_id?: number;
  tag_match_position?: TagMatchPosition;
  require_delimiter?: boolean;
  // Compound conditions (takes precedence if set)
  conditions?: NormalizationCondition[];
  condition_logic?: NormalizationConditionLogic;
  // Action fields
  action_type: NormalizationActionType;
  action_value?: string;
  // Else action
  else_action_type?: NormalizationActionType;
  else_action_value?: string;
}

// Result of testing a single rule
export interface TestRuleResult {
  matched: boolean;
  before: string;
  after: string;
  match_start: number | null;
  match_end: number | null;
  matched_tag: string | null;  // The tag that matched (for tag_group conditions)
  else_applied: boolean;  // True if else action was applied
}

// Transformation detail in batch test result
export interface NormalizationTransformation {
  rule_id: number;
  before: string;
  after: string;
}

// Result of normalizing a single text through all rules
export interface NormalizationResult {
  original: string;
  normalized: string;
  changed?: boolean;
  rules_applied?: number[];
  transformations?: NormalizationTransformation[];
}

// Response from batch normalization
export interface NormalizationBatchResponse {
  results: NormalizationResult[];
}

// Single row of the apply-to-channels preview diff (GH-104)
export interface ApplyToChannelsDiffRow {
  channel_id: number;
  current_name: string;
  proposed_name: string;
  normalized_core: string;
  channel_number_prefix: string;
  group_id: number | null;
  group_name: string | null;
  collision: boolean;
  collision_target_id: number | null;
  collision_target_name: string | null;
  collision_target_group_id: number | null;
  collision_target_group_name: string | null;
  suggested_action: 'rename' | 'merge' | 'skip';
  // bd-eio04.12: per-rule trace so the UI can render a "Rules fired"
  // drawer that matches the Test Rules preview shape.
  transformations?: NormalizationTransformation[];
}

// Response from dry-run apply-to-channels
export interface ApplyToChannelsDryRunResponse {
  dry_run: true;
  diffs: ApplyToChannelsDiffRow[];
  channels_with_changes: number;
}

// Per-row override sent when executing apply-to-channels
export type ApplyToChannelsAction = 'rename' | 'merge' | 'skip';

export interface ApplyToChannelsActionOverride {
  channel_id: number;
  action: ApplyToChannelsAction;
  merge_target_id?: number;
}

// Response from executing apply-to-channels
export interface ApplyToChannelsExecuteResponse {
  dry_run: false;
  status: string;
  renamed: Array<{ channel_id: number; old_name: string; new_name: string }>;
  merged: Array<{ channel_id: number; target_id: number; streams_added: number }>;
  skipped: Array<{ channel_id: number; reason: string }>;
  errors: Array<{ channel_id: number; error: string }>;
  // bd-eio04.12: correlates the audit-log entry with the rule-set that
  // was active when the bulk apply ran.
  rule_set_hash?: string;
}

// Migration status response
export interface NormalizationMigrationStatus {
  builtin_groups: number;
  custom_groups: number;
  builtin_rules: number;
  custom_rules: number;
  total_groups: number;
  total_rules: number;
  migration_complete: boolean;
}

// Migration run response
export interface NormalizationMigrationResult {
  groups_created: number;
  rules_created: number;
  skipped: boolean;
}

// =============================================================================
// M3U Change Tracking Types
// =============================================================================

// Change type for M3U playlist changes
export type M3UChangeType = 'group_added' | 'group_removed' | 'streams_added' | 'streams_removed';

// Digest email frequency options
export type M3UDigestFrequency = 'immediate' | 'hourly' | 'daily' | 'weekly';

// Group data within a snapshot
export interface M3USnapshotGroupData {
  name: string;
  stream_count: number;
}

// Point-in-time snapshot of M3U playlist state
export interface M3USnapshot {
  id: number;
  m3u_account_id: number;
  snapshot_time: string;  // ISO timestamp
  groups_data: {
    groups: M3USnapshotGroupData[];
  };
  total_streams: number;
  created_at: string;  // ISO timestamp
}

// Individual change log entry
export interface M3UChangeLog {
  id: number;
  m3u_account_id: number;
  change_time: string;  // ISO timestamp
  change_type: M3UChangeType;
  group_name: string | null;
  stream_names: string[];
  count: number;
  enabled: boolean;  // Whether the group is enabled in the M3U
  snapshot_id: number | null;
}

// Paginated response for M3U changes
export interface M3UChangesResponse {
  results: M3UChangeLog[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
  m3u_account_id?: number;  // Present when filtering by account
}

// Summary statistics for M3U changes
export interface M3UChangeSummary {
  total_changes: number;
  groups_added: number;
  groups_removed: number;
  streams_added: number;
  streams_removed: number;
  accounts_affected: number[];
  since: string;  // ISO timestamp
}

// Settings for M3U change digest emails
export interface M3UDigestSettings {
  id: number;
  enabled: boolean;
  frequency: M3UDigestFrequency;
  email_recipients: string[];
  include_group_changes: boolean;
  include_stream_changes: boolean;
  show_detailed_list: boolean;
  min_changes_threshold: number;
  send_to_discord: boolean;  // Send digest to every Discord alert method that accepts Info / M3U refreshes
  send_to_webhook: boolean;  // Send digest (ecm.alert.v1, category m3u_digest) to every generic webhook that accepts Info / M3U refreshes
  exclude_group_patterns: string[];  // Regex patterns to exclude groups from digest
  exclude_stream_patterns: string[];  // Regex patterns to exclude streams from digest
  // GH #1069: regex patterns that scope the digest to chosen groups/streams.
  // Both empty = every group and stream is in scope. When either is set, a
  // change is reported only if its group matches a group include pattern or
  // some of its stream names match a stream include pattern; the exclude
  // patterns still apply on top and win.
  include_group_patterns: string[];
  include_stream_patterns: string[];
  // M3U account IDs to include in digest NOTIFICATIONS (GH #496). DB change
  // logging is never filtered by this -- only what gets emailed/Discorded.
  // Empty array = all accounts (default, unchanged behavior).
  account_ids: number[];
  last_digest_at: string | null;  // ISO timestamp
  created_at: string;  // ISO timestamp
  updated_at: string;  // ISO timestamp
}

// Request to update digest settings
export interface M3UDigestSettingsUpdate {
  enabled?: boolean;
  frequency?: M3UDigestFrequency;
  email_recipients?: string[];
  include_group_changes?: boolean;
  include_stream_changes?: boolean;
  show_detailed_list?: boolean;
  min_changes_threshold?: number;
  send_to_discord?: boolean;
  send_to_webhook?: boolean;
  exclude_group_patterns?: string[];
  exclude_stream_patterns?: string[];
  include_group_patterns?: string[];
  include_stream_patterns?: string[];
  account_ids?: number[];
}

// =============================================================================
// Video Player / Stream Preview Types
// =============================================================================

// Player state for video playback
export type VideoPlayerState = 'idle' | 'loading' | 'playing' | 'paused' | 'error' | 'ended';

// Error types that can occur during playback
export interface VideoPlayerError {
  code: string;
  message: string;
  details?: string;
}

// Props for the VideoPlayer component
export interface VideoPlayerProps {
  // Stream URL to play (MPEG-TS stream via proxy)
  src: string;
  // Optional: Auto-start playback when component mounts
  autoPlay?: boolean;
  // Optional: Show native video controls
  controls?: boolean;
  // Optional: Mute audio by default
  muted?: boolean;
  // Optional: CSS class name for styling
  className?: string;
  // Optional: Width (CSS value or number for pixels)
  width?: string | number;
  // Optional: Height (CSS value or number for pixels)
  height?: string | number;
  // Callback when player state changes
  onStateChange?: (state: VideoPlayerState) => void;
  // Callback when an error occurs
  onError?: (error: VideoPlayerError) => void;
  // Callback when playback starts
  onPlay?: () => void;
  // Callback when playback pauses
  onPause?: () => void;
  // Callback when stream ends
  onEnded?: () => void;
}

// Props for the PreviewStreamModal component
export interface PreviewStreamModalProps {
  // Whether the modal is open
  isOpen: boolean;
  // Callback to close the modal
  onClose: () => void;
  // Stream to preview (contains URL and metadata) - mutually exclusive with channel
  stream?: Stream | null;
  // Channel to preview - mutually exclusive with stream
  channel?: Channel | null;
  // Optional: Channel name for display in modal header (used when previewing a stream)
  channelName?: string;
  // Optional: M3U provider name for display (used when previewing a stream)
  providerName?: string;
}

// =============================================================================
// Enhanced Statistics Types (v0.11.0)
// =============================================================================

// Top viewer entry in unique viewers summary
export interface TopViewer {
  // In by-IP mode this is the client IP. In by-user mode it carries the group
  // identity = COALESCE(username, ip_address): the username when resolved, else
  // the IP fallback (enhancedchannelmanager-2sfpt #3).
  ip_address: string;
  // Resolved username, or null when grouping by IP / when the viewer fell back
  // to their IP. UI renders ``username ?? ip_address``.
  username?: string | null;
  connection_count: number;
  total_watch_seconds: number;
}

// Daily unique viewer count for charts
export interface DailyUniqueCount {
  date: string;  // ISO date string (YYYY-MM-DD)
  unique_count: number;
}

// Summary of unique viewer statistics
export interface UniqueViewersSummary {
  period_days: number;
  total_unique_viewers: number;
  today_unique_viewers: number;
  total_connections: number;
  avg_watch_seconds: number;
  top_viewers: TopViewer[];
  daily_unique: DailyUniqueCount[];
}

// Per-channel bandwidth statistics
export interface ChannelBandwidthStats {
  channel_id: string;
  channel_name: string;
  total_bytes: number;
  total_connections: number;
  total_watch_seconds: number;
  peak_clients: number;
}

// Unique viewers per channel
export interface ChannelUniqueViewers {
  channel_id: string;
  channel_name: string;
  unique_viewers: number;
  total_connections: number;
  total_watch_seconds: number;
}

// =============================================================================
// Popularity Types (v0.11.0)
// =============================================================================

// Trend direction
export type PopularityTrend = 'up' | 'down' | 'stable';

// Channel popularity score
export interface ChannelPopularityScore {
  id: number;
  channel_id: string;
  channel_name: string;
  score: number;
  rank: number | null;
  watch_count_7d: number;
  watch_time_7d: number;
  unique_viewers_7d: number;
  bandwidth_7d: number;
  trend: PopularityTrend;
  trend_percent: number;
  previous_score: number | null;
  previous_rank: number | null;
  calculated_at: string;  // ISO timestamp
  created_at: string;
  updated_at: string;
}

// Paginated popularity rankings response
export interface PopularityRankingsResponse {
  total: number;
  rankings: ChannelPopularityScore[];
}

// Result of popularity calculation
export interface PopularityCalculationResult {
  channels_scored: number;
  channels_updated: number;
  channels_created: number;
  top_channels: {
    channel_id: string;
    channel_name: string;
    score: number;
    rank: number;
  }[];
}

// =============================================================================
// Watch History Types (v0.11.0)
// =============================================================================

// Individual watch session record
export interface WatchHistoryEntry {
  id: number;
  channel_id: string;
  channel_name: string;
  ip_address: string;
  user_id: number | null;
  username: string | null;
  date: string;  // ISO date string (YYYY-MM-DD)
  connected_at: string;  // ISO timestamp
  disconnected_at: string | null;  // ISO timestamp or null if still watching
  watch_seconds: number;
}

// Summary statistics for watch history
export interface WatchHistorySummary {
  unique_channels: number;
  unique_ips: number;
  total_watch_seconds: number;
}

// Paginated watch history response
export interface WatchHistoryResponse {
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
  summary: WatchHistorySummary;
  history: WatchHistoryEntry[];
}

// =============================================================================
// Watch-Time by User (v0.17.0 — GH-62, bd-skqln.5/.6)
// =============================================================================
//
// Backend endpoints: GET /api/stats/watch-time and
// GET /api/stats/watch-time/{user_id}. Both return the envelope
// { data, meta: { from_iso, to_iso, group_by, total_rows }, pagination: null }.
// Both are admin-only — non-admin callers receive 403.

// bd-fm23o (final bead of EPIC bd-2cenq — Emby user attribution):
// ``attribution_source`` discriminates between Dispatcharr-side and
// Emby-side attribution chains. When ``"emby"``, the ``username`` field
// is the resolved Emby username (rather than the Dispatcharr-side proxy
// account that ECM would otherwise see) and the UI renders a "via Emby"
// badge so the operator knows the attribution path. ``"dispatcharr"`` is
// the pre-bd-fm23o default for sessions with no Emby attribution.
// Extended by bd-r5f0c.5 to include 'plex' and 'jellyfin' variants.
// The canonical definition is at the top of this file (line ~371).

// Row shape for /watch-time with group_by=total
export interface WatchTimeUserTotalRow {
  user_id: number;
  username: string | null;
  attribution_source: AttributionSource;
  total_watch_seconds: number;
  last_watched: string | null;  // ISO-8601 UTC, e.g. "2026-05-13T12:34:56Z"
}

// Row shape for /watch-time with group_by=day
export interface WatchTimeUserDayRow {
  user_id: number;
  username: string | null;
  attribution_source: AttributionSource;
  day: string;  // "YYYY-MM-DD" (UTC)
  watch_seconds: number;
}

// Row shape for /watch-time/{user_id}
//
// ``latest_stream_id`` + ``latest_stream_name`` (bd-kh23e) carry the
// most-recently-watched stream identity on the channel within the
// window (``MAX(observed_at)`` per channel). Both may be ``null`` for
// pre-kh23e rows or rows where the resolver could not attribute the
// active stream. The UI composes ``[<provider>] - <stream_name>`` from
// these + the M3U accounts side-load.
export interface WatchTimeChannelRow {
  channel_id: string;
  channel_name: string;
  total_watch_seconds: number;
  session_count: number;
  last_watched: string | null;
  latest_stream_id: number | null;
  latest_stream_name: string | null;
}

export interface WatchTimeMeta {
  from_iso: string | null;
  to_iso: string | null;
  group_by: string;  // "total" | "day" | "channel"
  total_rows: number;
}

export interface WatchTimeEnvelope<TRow> {
  data: TRow[];
  meta: WatchTimeMeta;
  pagination: null;
}

export type WatchTimeTotalsResponse = WatchTimeEnvelope<WatchTimeUserTotalRow>;
export type WatchTimeDailyResponse = WatchTimeEnvelope<WatchTimeUserDayRow>;
export type WatchTimeChannelBreakdownResponse = WatchTimeEnvelope<WatchTimeChannelRow>;

// =============================================================================
// Per-Provider Stats (v0.17.0 — GH-59, bd-skqln.16/.18)
// =============================================================================
//
// Backend endpoints (all admin-only — non-admin callers receive 403):
//   GET /api/stats/providers/buffering        ?window=7d|30d|90d&bucket=hour|day
//   GET /api/stats/providers/watch-time       ?window=7d|30d|90d
//   GET /api/stats/providers/channel-heatmap  ?window=7d|30d|90d&top_n=1..500
//   GET /api/stats/providers/bitrate          ?window=7d|30d|90d&bucket=hour|day
//
// All four return the standard {data, meta, pagination: null} envelope.
// ``provider_id`` may be ``null`` — that's the "Unknown" attribution-gap
// bucket the operator must see explicitly (UX directive 2026-05-13).

export type ProviderStatsWindow = '7d' | '30d' | '90d';
export type ProviderStatsBucket = 'hour' | 'day';

// Row shape for /providers/buffering
//
// bd-ov5vb (2026-05-15): the backend ingest layer was broadened to cover
// every Dispatcharr channel-health event_type, not just
// ``channel_buffering`` (which is rare on real installs). The endpoint
// now returns per-type counters paired with a pre-summed total. The
// URL path stays ``/buffering`` for back-compat with any external
// dashboard or alerting consumer; the response is additive — the
// pre-bd-ov5vb ``buffer_event_count`` field is preserved verbatim.
//
// Renaming note: the bd-1x5v0 Providers panel relabels the column
// from "Buffering" to "Channel events" and surfaces the breakdown via
// a hover tooltip; the rename does not propagate to the type shape so
// that any other consumer of this response stays unaffected.
export interface ProviderBufferingRow {
  provider_id: number | null;
  time_bucket: string;  // ISO-8601 with trailing Z, floored to hour or day
  buffer_event_count: number;
  reconnect_event_count: number;
  error_event_count: number;
  switch_event_count: number;
  total_event_count: number;
}

// Row shape for /providers/watch-time
export interface ProviderWatchTimeRow {
  provider_id: number | null;
  total_watch_seconds: number;
}

// Row shape for /providers/channel-heatmap — one cell of the 2D grid
//
// ``latest_stream_id`` + ``latest_stream_name`` (bd-kh23e) carry the
// most-recently-observed stream identity for the (provider, channel)
// cell within the window (``MAX(observed_at)`` per cell). Both may be
// ``null`` for pre-kh23e rows or rows where the resolver could not
// attribute the active stream. The frontend's heatmap data-table
// fallback renders these as ``[<provider>] - <stream_name>``.
export interface ProviderHeatmapRow {
  provider_id: number | null;
  channel_id: string;
  channel_name: string;
  bytes: number;
  latest_stream_id: number | null;
  latest_stream_name: string | null;
}

// Row shape for /providers/bitrate
export interface ProviderBitrateRow {
  provider_id: number | null;
  time_bucket: string;
  bitrate_bps: number;
}

export interface ProviderStatsMeta {
  from_iso: string | null;
  to_iso: string | null;
  total_rows: number;
  window?: ProviderStatsWindow;
  bucket?: ProviderStatsBucket;
  top_n?: number;
}

export interface ProviderStatsEnvelope<TRow> {
  data: TRow[];
  meta: ProviderStatsMeta;
  pagination: null;
}

export type ProviderBufferingResponse = ProviderStatsEnvelope<ProviderBufferingRow>;
export type ProviderWatchTimeResponse = ProviderStatsEnvelope<ProviderWatchTimeRow>;
export type ProviderHeatmapResponse = ProviderStatsEnvelope<ProviderHeatmapRow>;
export type ProviderBitrateResponse = ProviderStatsEnvelope<ProviderBitrateRow>;

// =============================================================================
// Provider Stream Usage (GH-482, bd-n5cwp)
// =============================================================================
//
// GET /api/stats/providers/stream-usage — NOT admin-gated (Dispatcharr-derived
// catalog/assignment data, same trust tier as GET /api/stats/channels — not
// per-user watch history like the ProviderStats family above).
//
// Two counting metrics, both surfaced intentionally:
//   * assigned_streams (PRIMARY) — distinct streams from this provider
//     assigned to >=1 channel. A stream in 3 channels still counts once.
//   * total_assignments (secondary) — SUM of channel-memberships across
//     those streams (a stream in 2 channels counts twice) — surfaces
//     providers whose streams get heavily reused across channels.
// total_streams (provider's full catalog size) + utilization_pct
// (assigned_streams / total_streams) give scale/context.
//
// provider_id is null for the synthetic "Unknown" bucket (an assigned
// stream whose m3u_account didn't resolve to a known/current provider).
export interface ProviderStreamUsageRow {
  provider_id: number | null;
  provider_name: string;
  total_streams: number;
  assigned_streams: number;
  total_assignments: number;
  utilization_pct: number;
}

export interface ProviderStreamUsageMeta {
  total_rows: number;
  // Bead enhancedchannelmanager-pwrjw: true when an upstream lookup failed
  // (a provider's total, or a batch of assigned streams), so the counts are
  // incomplete. Optional: older backends omit it.
  partial?: boolean;
  // Assigned streams whose provider could not be looked up; they are left
  // out of every row.
  unresolved_streams?: number;
}

export interface ProviderStreamUsageResponse {
  data: ProviderStreamUsageRow[];
  meta: ProviderStreamUsageMeta;
  pagination: null;
}

// =============================================================================
// Authentication Types
// =============================================================================

// User information
export interface User {
  id: number;
  username: string;
  email: string | null;
  display_name: string | null;
  is_admin: boolean;
  is_active: boolean;
  auth_provider: string;
  external_id: string | null;
}

// Auth status from server
export interface AuthStatus {
  setup_complete: boolean;
  require_auth: boolean;
  enabled_providers: string[];
  primary_auth_mode: string;
  smtp_configured: boolean;
}

// Auth provider info
export interface AuthProviderInfo {
  type: string;
  name: string;
  enabled: boolean;
}

// Auth providers response
export interface AuthProvidersResponse {
  providers: AuthProviderInfo[];
}

// Login response
export interface LoginResponse {
  user: User;
  message: string;
  /** Seconds until the access token issued with this response expires (bd-3ymo4). */
  access_token_expires_in?: number | null;
}

// Current user response
export interface MeResponse {
  user: User;
  /** Remaining seconds until the current access token expires (bd-3ymo4). */
  access_token_expires_in?: number | null;
}

// Logout response
export interface LogoutResponse {
  message: string;
}

// Refresh response
export interface RefreshResponse {
  message: string;
  /** Seconds until the freshly minted access token expires (bd-3ymo4). */
  access_token_expires_in?: number | null;
}

// Setup required check response
export interface SetupRequiredResponse {
  required: boolean;
}

// Setup request (first admin creation)
export interface SetupRequest {
  username: string;
  email: string;
  password: string;
}

// Setup response
export interface SetupResponse {
  user: User;
  message: string;
}

// =============================================================================
// Admin Auth Settings Types
// =============================================================================

// Auth settings (public - no secrets)
export interface AuthSettingsPublic {
  require_auth: boolean;
  primary_auth_mode: string;
  // Local auth
  local_enabled: boolean;
  local_min_password_length: number;
  // Dispatcharr
  dispatcharr_enabled: boolean;
  dispatcharr_auto_create_users: boolean;
}

// Auth settings update request (partial)
export interface AuthSettingsUpdate {
  require_auth?: boolean;
  primary_auth_mode?: string;
  // Local
  local_enabled?: boolean;
  local_min_password_length?: number;
  // Dispatcharr
  dispatcharr_enabled?: boolean;
  dispatcharr_auto_create_users?: boolean;
  // Typed confirmation, required by the server only when this update turns
  // require_auth from true to false (bead enhancedchannelmanager-04c0u.12.1).
  confirm?: string;
}

// =============================================================================
// Admin User Management Types
// =============================================================================

// User list response
export interface UserListResponse {
  users: User[];
  total: number;
}

// User detail response
export interface UserDetailResponse {
  user: User;
  session_count: number;
  last_login_at: string | null;
  created_at: string;
}

// User update request
export interface UserUpdateRequest {
  is_admin?: boolean;
  is_active?: boolean;
  display_name?: string;
  email?: string;
}

// User update response
export interface UserUpdateResponse {
  user: User;
  message: string;
}

// =============================================================================
// User Profile Types
// =============================================================================

// Update profile request
export interface UpdateProfileRequest {
  display_name?: string;
  email?: string;
}

// Update profile response
export interface UpdateProfileResponse {
  user: User;
  message: string;
}

// Change password request
export interface ChangePasswordRequest {
  current_password: string;
  new_password: string;
}

// Change password response
export interface ChangePasswordResponse {
  message: string;
}

// =============================================================================
// Linked Identity Types (Account Linking)
// =============================================================================

// Provider types for identities
export type IdentityProvider = 'local' | 'dispatcharr' | 'oidc' | 'saml' | 'ldap';

// A linked identity for a user account
export interface UserIdentity {
  id: number;
  user_id: number;
  provider: IdentityProvider;
  external_id: string | null;
  identifier: string;
  linked_at: string;  // ISO timestamp
  last_used_at: string | null;  // ISO timestamp
}

// Response from GET /api/auth/identities
export interface LinkedIdentitiesResponse {
  identities: UserIdentity[];
}

// Request to link a new identity
export interface LinkIdentityRequest {
  provider: IdentityProvider;
  username: string;
  password: string;
}

// Response from POST /api/auth/identities/link
export interface LinkIdentityResponse {
  identity: UserIdentity;
  message: string;
}

// Response from DELETE /api/auth/identities/{id}
export interface UnlinkIdentityResponse {
  message: string;
}

// =============================================================================
// TLS Certificate Management Types
// =============================================================================

// TLS status response
export interface TLSStatus {
  enabled: boolean;
  mode: 'letsencrypt' | 'manual' | 'none';
  domain: string | null;
  https_port: number;
  cert_issued_at: string | null;
  cert_expires_at: string | null;
  cert_subject: string | null;
  cert_issuer: string | null;
  days_until_expiry: number | null;
  auto_renew: boolean;
  last_renewal_attempt: string | null;
  last_renewal_error: string | null;
  has_certificate: boolean;
  certificate_valid: boolean;
  // Break-glass visibility (bead enhancedchannelmanager-04c0u.9). The stored
  // flag alone cannot show the hazard: an operator who recovered with the
  // ECM_ALLOW_HTTP_SESSION_COOKIES environment variable and then forgot the
  // line saw an unchecked box and an "Encrypted" badge while every session
  // cookie shipped without Secure.
  allow_http_session_cookies: boolean;
  http_session_cookies_env_override: boolean;
  session_cookies_plaintext: boolean;
}

// TLS settings (for form)
export interface TLSSettings {
  enabled: boolean;
  mode: 'letsencrypt' | 'manual';
  domain: string;
  https_port: number;
  acme_email: string;
  use_staging: boolean;
  dns_provider: string;
  dns_api_token: string;  // Cloudflare API token
  dns_zone_id: string;
  // AWS Route53 credentials
  aws_access_key_id: string;
  aws_secret_access_key: string;
  aws_region: string;
  auto_renew: boolean;
  renew_days_before_expiry: number;
  allow_http_session_cookies: boolean;
}

// TLS configure request
export interface TLSConfigureRequest {
  enabled: boolean;
  mode: 'letsencrypt' | 'manual';
  domain: string;
  https_port: number;
  acme_email: string;
  use_staging: boolean;
  dns_provider: string;
  dns_api_token: string;  // Cloudflare API token
  dns_zone_id: string;
  // AWS Route53 credentials
  aws_access_key_id: string;
  aws_secret_access_key: string;
  aws_region: string;
  auto_renew: boolean;
  renew_days_before_expiry: number;
  allow_http_session_cookies: boolean;
}

// Certificate request response
export interface CertificateRequestResponse {
  success: boolean;
  message: string;
  // DNS-01 challenge info (when manual DNS setup required)
  txt_record_name?: string;
  txt_record_value?: string;
  cert_expires_at?: string;
}

// DNS provider test request
export interface DNSProviderTestRequest {
  provider: string;
  api_token: string;  // Cloudflare API token
  zone_id: string;
  domain: string;
  // AWS Route53 credentials
  aws_access_key_id: string;
  aws_secret_access_key: string;
  aws_region: string;
}

// DNS provider test response
export interface DNSProviderTestResponse {
  success: boolean;
  message: string;
  zone_id?: string;
}

// =============================================================================
// Enhanced Dummy EPG Types (v0.14.0)
// =============================================================================

// A single substitution pair in a profile
export interface SubstitutionPair {
  find: string;
  replace: string;
  is_regex: boolean;
  enabled: boolean;
}

// Substitution step result (from preview)
export interface SubstitutionStep {
  find: string;
  replace: string;
  is_regex: boolean;
  before: string;
  after: string;
  changed?: boolean;
}

// Pattern variant for multi-variant support
export interface PatternVariant {
  name: string;
  title_pattern: string | null;
  time_pattern: string | null;
  date_pattern: string | null;
  title_template: string | null;
  description_template: string | null;
  channel_logo_url_template: string | null;
  program_poster_url_template: string | null;
  pattern_builder_examples: string | null;
  upcoming_title_template: string | null;
  upcoming_description_template: string | null;
  ended_title_template: string | null;
  ended_description_template: string | null;
  fallback_title_template: string | null;
  fallback_description_template: string | null;
}

// Dummy EPG profile configuration
export interface DummyEPGProfile {
  id: number;
  name: string;
  enabled: boolean;
  name_source: 'channel' | 'stream';
  stream_index: number;
  title_pattern: string | null;
  time_pattern: string | null;
  date_pattern: string | null;
  substitution_pairs: SubstitutionPair[];
  title_template: string | null;
  description_template: string | null;
  upcoming_title_template: string | null;
  upcoming_description_template: string | null;
  ended_title_template: string | null;
  ended_description_template: string | null;
  fallback_title_template: string | null;
  fallback_description_template: string | null;
  event_timezone: string;
  output_timezone: string | null;
  program_duration: number;
  categories: string | null;
  channel_logo_url_template: string | null;
  program_poster_url_template: string | null;
  tvg_id_template: string;
  include_date_tag: boolean;
  include_live_tag: boolean;
  include_new_tag: boolean;
  pattern_builder_examples: string | null;
  pattern_variants: PatternVariant[];
  channel_group_ids: number[];
  last_generated_at: string | null;
  created_at: string | null;
  updated_at: string | null;
  // Included in list responses
  group_count?: number;
}

// Request to create a profile
export interface DummyEPGProfileCreateRequest {
  name: string;
  enabled?: boolean;
  name_source?: 'channel' | 'stream';
  stream_index?: number;
  title_pattern?: string;
  time_pattern?: string;
  date_pattern?: string;
  substitution_pairs?: SubstitutionPair[];
  title_template?: string;
  description_template?: string;
  upcoming_title_template?: string;
  upcoming_description_template?: string;
  ended_title_template?: string;
  ended_description_template?: string;
  fallback_title_template?: string;
  fallback_description_template?: string;
  event_timezone?: string;
  output_timezone?: string;
  program_duration?: number;
  categories?: string;
  channel_logo_url_template?: string;
  program_poster_url_template?: string;
  tvg_id_template?: string;
  include_date_tag?: boolean;
  include_live_tag?: boolean;
  include_new_tag?: boolean;
  pattern_builder_examples?: string;
  pattern_variants?: PatternVariant[];
  channel_group_ids?: number[];
}

// Request to update a profile (partial)
export interface DummyEPGProfileUpdateRequest {
  name?: string;
  enabled?: boolean;
  name_source?: 'channel' | 'stream';
  stream_index?: number;
  title_pattern?: string | null;
  time_pattern?: string | null;
  date_pattern?: string | null;
  substitution_pairs?: SubstitutionPair[];
  title_template?: string | null;
  description_template?: string | null;
  upcoming_title_template?: string | null;
  upcoming_description_template?: string | null;
  ended_title_template?: string | null;
  ended_description_template?: string | null;
  fallback_title_template?: string | null;
  fallback_description_template?: string | null;
  event_timezone?: string;
  output_timezone?: string | null;
  program_duration?: number;
  categories?: string | null;
  channel_logo_url_template?: string | null;
  program_poster_url_template?: string | null;
  tvg_id_template?: string;
  include_date_tag?: boolean;
  include_live_tag?: boolean;
  include_new_tag?: boolean;
  pattern_builder_examples?: string | null;
  pattern_variants?: PatternVariant[];
  channel_group_ids?: number[];
}

// Preview request (no DB)
export interface DummyEPGPreviewRequest {
  sample_name: string;
  substitution_pairs?: SubstitutionPair[];
  title_pattern?: string;
  time_pattern?: string;
  date_pattern?: string;
  title_template?: string;
  description_template?: string;
  upcoming_title_template?: string;
  upcoming_description_template?: string;
  ended_title_template?: string;
  ended_description_template?: string;
  fallback_title_template?: string;
  fallback_description_template?: string;
  event_timezone?: string;
  output_timezone?: string;
  program_duration?: number;
  channel_logo_url_template?: string;
  program_poster_url_template?: string;
  pattern_variants?: PatternVariant[];
  include_trace?: boolean;
}

// One step in the per-field trace returned when include_trace=true.
export type DummyEPGPreviewTraceStep =
  | { kind: 'literal'; text: string }
  | {
      kind: 'placeholder';
      raw: string;
      group_name: string;
      initial_value: string;
      pipes: DummyEPGPreviewPipeStep[];
      final_value: string;
    }
  | {
      kind: 'conditional';
      condition: string;
      kind_detail: 'truthy' | 'equality' | 'regex';
      taken: boolean;
      value: string;
      body: DummyEPGPreviewTraceStep[];
    };

export interface DummyEPGPreviewPipeStep {
  transform: string;
  arg: string | null;
  input: string;
  output: string;
  /** Provenance note for synthesised steps (e.g. the legacy _normalize suffix). */
  source?: string;
}

// Batch preview request
export interface DummyEPGBatchPreviewRequest {
  sample_names: string[];
  substitution_pairs?: SubstitutionPair[];
  title_pattern?: string;
  time_pattern?: string;
  date_pattern?: string;
  title_template?: string;
  description_template?: string;
  upcoming_title_template?: string;
  upcoming_description_template?: string;
  ended_title_template?: string;
  ended_description_template?: string;
  fallback_title_template?: string;
  fallback_description_template?: string;
  event_timezone?: string;
  output_timezone?: string;
  program_duration?: number;
  channel_logo_url_template?: string;
  program_poster_url_template?: string;
  pattern_variants?: PatternVariant[];
}

// Preview result
export interface DummyEPGPreviewResult {
  original_name: string;
  substituted_name: string;
  substitution_steps: SubstitutionStep[];
  matched: boolean;
  matched_variant: string | null;
  groups: Record<string, string> | null;
  /**
   * Batch endpoint only (bead hirm6): true when the Event Sync matcher
   * would actually build a start time from the captured groups — valid
   * month name, hour <= 23, a real calendar date ("45 Jul" is captured
   * but invalid). Computed server-side from the matcher's own semantics;
   * drives the Test Patterns panel's honest "Parsed" verdict.
   */
  event_sync_start_valid?: boolean;
  time_variables: Record<string, string> | null;
  rendered: {
    title: string;
    description: string;
    upcoming_title: string;
    upcoming_description: string;
    ended_title: string;
    ended_description: string;
    fallback_title: string;
    fallback_description: string;
    channel_logo_url: string;
    program_poster_url: string;
  };
  // Present when the request set include_trace=true. Keys are template field
  // names (title_template, description_template, etc.); values are the
  // step-by-step render trace for that field.
  traces?: Record<string, DummyEPGPreviewTraceStep[]>;
}

// Channel assignment for Dummy EPG profiles
export interface DummyEPGChannelAssignment {
  id: number;
  profile_id: number;
  channel_id: number;
  channel_name: string;
}

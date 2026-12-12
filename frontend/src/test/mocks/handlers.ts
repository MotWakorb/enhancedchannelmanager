/**
 * MSW request handlers for mocking API endpoints.
 *
 * These handlers intercept HTTP requests and return mock responses,
 * enabling realistic API testing without a backend.
 */
import { http, HttpResponse } from 'msw'
import type { ExecutionLogEntry, ExecutionLogFilterCategory, RollbackNotReverted } from '../../types/channelPipeline'

// API base URL
const API_BASE = '/api'

// =============================================================================
// Mock Data Factories
// =============================================================================

let idCounter = 1000

export function resetIdCounter(): void {
  idCounter = 1000
}

function nextId(): number {
  return ++idCounter
}

export function createMockChannel(overrides: Partial<MockChannel> = {}): MockChannel {
  const id = overrides.id ?? nextId()
  return {
    id,
    uuid: `channel-uuid-${id}`,
    name: `Test Channel ${id}`,
    channel_number: id,
    channel_group_id: 1,
    tvg_id: null,
    tvc_guide_stationid: null,
    epg_data_id: null,
    streams: [id],
    stream_profile_id: null,
    logo_id: null,
    auto_created: false,
    auto_created_by: null,
    auto_created_by_name: null,
    ...overrides,
  }
}

export function createMockChannelGroup(overrides: Partial<MockChannelGroup> = {}): MockChannelGroup {
  const id = overrides.id ?? nextId()
  return {
    id,
    name: `Test Group ${id}`,
    channel_count: 0,
    ...overrides,
  }
}

export function createMockStream(overrides: Partial<MockStream> = {}): MockStream {
  const id = overrides.id ?? nextId()
  return {
    id,
    name: `Test Stream ${id}`,
    url: `http://test.stream/${id}.m3u8`,
    m3u_account: 1,
    channel_group_name: 'Test Group',
    logo_url: null,
    ...overrides,
  }
}

export function createMockScheduledTask(overrides: Partial<MockScheduledTask> = {}): MockScheduledTask {
  const id = overrides.id ?? nextId()
  return {
    id,
    task_id: overrides.task_id ?? `task_${id}`,
    task_name: `Test Task ${id}`,
    description: 'A test task',
    enabled: true,
    schedule_type: 'manual',
    interval_seconds: null,
    cron_expression: null,
    schedule_time: null,
    timezone: 'America/New_York',
    config: null,
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
    last_run_at: null,
    next_run_at: null,
    ...overrides,
  }
}

export function createMockAlertMethod(overrides: Partial<MockAlertMethod> = {}): MockAlertMethod {
  const id = overrides.id ?? nextId()
  return {
    id,
    name: `Test Alert ${id}`,
    method_type: 'discord',
    enabled: true,
    config: { webhook_url: '********' },
    notify_info: false,
    notify_success: true,
    notify_warning: true,
    notify_error: true,
    alert_sources: null,
    last_sent_at: null,
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
    ...overrides,
  }
}

export function createMockNotification(overrides: Partial<MockNotification> = {}): MockNotification {
  const id = overrides.id ?? nextId()
  return {
    id,
    type: 'info',
    title: `Test Notification ${id}`,
    message: 'This is a test notification',
    read: false,
    source: 'test',
    source_id: `source_${id}`,
    action_label: null,
    action_url: null,
    metadata: null,
    created_at: new Date().toISOString(),
    read_at: null,
    expires_at: null,
    ...overrides,
  }
}

export function createMockChannelPipelineRule(overrides: Partial<MockChannelPipelineRule> = {}): MockChannelPipelineRule {
  const id = overrides.id ?? nextId()
  return {
    id,
    name: overrides.name ?? `Test Rule ${id}`,
    description: overrides.description ?? 'A test channel pipeline rule',
    enabled: overrides.enabled ?? true,
    priority: overrides.priority ?? id,
    active_from: overrides.active_from ?? null,
    active_until: overrides.active_until ?? null,
    conditions: overrides.conditions ?? [{ type: 'stream_name_contains', value: 'test' }],
    actions: overrides.actions ?? [{ type: 'create_channel', name_template: '{stream_name}' }],
    m3u_account_id: overrides.m3u_account_id ?? null,
    target_group_id: overrides.target_group_id ?? null,
    run_on_refresh: overrides.run_on_refresh ?? false,
    stop_on_first_match: overrides.stop_on_first_match ?? false,
    sort_field: overrides.sort_field ?? null,
    sort_order: overrides.sort_order ?? 'asc',
    probe_on_sort: overrides.probe_on_sort ?? false,
    sort_regex: overrides.sort_regex ?? null,
    stream_sort_field: overrides.stream_sort_field ?? null,
    stream_sort_order: overrides.stream_sort_order ?? 'asc',
    quality_tie_break_order: overrides.quality_tie_break_order ?? 'desc',
    quality_m3u_tie_break_enabled: overrides.quality_m3u_tie_break_enabled ?? true,
    normalization_group_ids: overrides.normalization_group_ids ?? [],
    skip_struck_streams: overrides.skip_struck_streams ?? false,
    orphan_action: overrides.orphan_action ?? 'delete',
    last_run_at: overrides.last_run_at ?? null,
    match_count: overrides.match_count ?? 0,
    created_at: overrides.created_at ?? new Date().toISOString(),
    updated_at: overrides.updated_at ?? new Date().toISOString(),
    event_sync_config: overrides.event_sync_config ?? null,
  }
}

export function createMockChannelPipelineExecution(overrides: Partial<MockChannelPipelineExecution> = {}): MockChannelPipelineExecution {
  const id = overrides.id ?? nextId()
  return {
    id,
    rule_id: overrides.rule_id ?? null,
    rule_name: overrides.rule_name ?? null,
    mode: overrides.mode ?? 'execute',
    triggered_by: overrides.triggered_by ?? 'manual',
    started_at: overrides.started_at ?? new Date().toISOString(),
    completed_at: overrides.completed_at ?? new Date().toISOString(),
    duration_seconds: overrides.duration_seconds ?? 1.5,
    status: overrides.status ?? 'completed',
    streams_evaluated: overrides.streams_evaluated ?? 100,
    streams_matched: overrides.streams_matched ?? 10,
    channels_created: overrides.channels_created ?? 5,
    channels_updated: overrides.channels_updated ?? 3,
    groups_created: overrides.groups_created ?? 1,
    streams_merged: overrides.streams_merged ?? 2,
    streams_skipped: overrides.streams_skipped ?? 0,
    streams_excluded: overrides.streams_excluded ?? 0,
    created_entities: overrides.created_entities ?? [],
    modified_entities: overrides.modified_entities ?? [],
    dry_run_results: overrides.dry_run_results ?? undefined,
    rolled_back_at: overrides.rolled_back_at ?? undefined,
    rolled_back_by: overrides.rolled_back_by ?? undefined,
    rollback_incomplete: overrides.rollback_incomplete ?? false,
    rollback_not_reverted: overrides.rollback_not_reverted ?? null,
    error: overrides.error ?? undefined,
    has_snapshot: overrides.has_snapshot ?? false,
    has_non_reversible_profile_changes: overrides.has_non_reversible_profile_changes ?? false,
    warnings: overrides.warnings ?? undefined,
    is_event_sync: overrides.is_event_sync ?? false,
    event_sync_summary: overrides.event_sync_summary ?? undefined,
    run_scope: overrides.run_scope ?? 'all',
    selected_rule_integrity: overrides.selected_rule_integrity ?? 'not_selected',
    selected_rule_ids: overrides.selected_rule_ids ?? [],
    selected_rule_outcomes: overrides.selected_rule_outcomes ?? [],
    execution_log: overrides.execution_log ?? undefined,
    execution_log_total: overrides.execution_log_total ?? undefined,
    execution_log_filtered_total: overrides.execution_log_filtered_total ?? undefined,
    execution_log_filter_counts: overrides.execution_log_filter_counts ?? undefined,
    execution_log_limit: overrides.execution_log_limit ?? undefined,
    execution_log_offset: overrides.execution_log_offset ?? undefined,
  }
}

// =============================================================================
// Type Definitions
// =============================================================================

interface MockChannel {
  id: number
  uuid: string
  name: string
  channel_number: number | null
  channel_group_id: number | null
  tvg_id: string | null
  tvc_guide_stationid: string | null
  epg_data_id: number | null
  streams: number[]
  stream_profile_id: number | null
  logo_id: number | null
  auto_created: boolean
  auto_created_by: number | null
  auto_created_by_name: string | null
}

interface MockChannelGroup {
  id: number
  name: string
  channel_count: number
}

interface MockStream {
  id: number
  name: string
  url: string
  m3u_account: number | null
  channel_group_name: string | null
  logo_url: string | null
}

interface MockProvider {
  id: number
  name: string
}

interface MockScheduledTask {
  id: number
  task_id: string
  task_name: string
  description: string | null
  enabled: boolean
  schedule_type: string
  interval_seconds: number | null
  cron_expression: string | null
  schedule_time: string | null
  timezone: string | null
  config: object | null
  created_at: string
  updated_at: string
  last_run_at: string | null
  next_run_at: string | null
}

interface MockAlertMethod {
  id: number
  name: string
  method_type: string
  enabled: boolean
  config: object
  notify_info: boolean
  notify_success: boolean
  notify_warning: boolean
  notify_error: boolean
  alert_sources: object | null
  last_sent_at: string | null
  created_at: string
  updated_at: string
}

interface MockNotification {
  id: number
  type: string
  title: string | null
  message: string
  read: boolean
  source: string | null
  source_id: string | null
  action_label: string | null
  action_url: string | null
  metadata: object | null
  created_at: string
  read_at: string | null
  expires_at: string | null
}

// v0.11.0 Enhanced Stats Types
interface MockPopularityScore {
  id: number
  channel_id: string
  channel_name: string
  score: number
  rank: number | null
  watch_count_7d: number | null
  watch_time_7d: number | null
  unique_viewers_7d: number | null
  bandwidth_7d: number | null
  trend: 'up' | 'down' | 'stable'
  trend_percent: number
  previous_score: number | null
  previous_rank: number | null
  calculated_at: string
  created_at: string
}

interface MockChannelPipelineRule {
  id: number
  name: string
  description: string | null
  enabled: boolean
  priority: number
  active_from?: string | null
  active_until?: string | null
  conditions: object[]
  actions: object[]
  m3u_account_id: number | null
  target_group_id: number | null
  run_on_refresh: boolean
  stop_on_first_match: boolean
  sort_field?: string | null
  sort_order?: 'asc' | 'desc'
  probe_on_sort?: boolean
  sort_regex?: string | null
  stream_sort_field?: string | null
  stream_sort_order?: 'asc' | 'desc'
  quality_tie_break_order?: 'asc' | 'desc'
  quality_m3u_tie_break_enabled?: boolean
  normalization_group_ids?: number[]
  skip_struck_streams?: boolean
  orphan_action?: 'delete' | 'move_uncategorized' | 'delete_and_cleanup_groups' | 'none'
  last_run_at: string | null
  match_count: number
  created_at: string
  updated_at: string
  event_sync_config?: object | null
}

interface MockChannelPipelineExecution {
  id: number
  rule_id: number | null
  rule_name: string | null
  mode: 'execute' | 'dry_run'
  triggered_by: 'manual' | 'scheduled' | 'm3u_refresh'
  started_at: string
  completed_at: string | null
  duration_seconds: number | null
  status: 'running' | 'completed' | 'completed_with_errors' | 'failed' | 'rolled_back' | 'capped' | 'abandoned' | 'interrupted'
  streams_evaluated: number
  streams_matched: number
  channels_created: number
  channels_updated: number
  groups_created: number
  streams_merged: number
  streams_skipped: number
  streams_excluded: number
  created_entities: object[]
  modified_entities: object[]
  execution_log?: ExecutionLogEntry[]
  execution_log_total?: number
  execution_log_filtered_total?: number
  execution_log_filter_counts?: Partial<Record<ExecutionLogFilterCategory, number>>
  execution_log_limit?: number
  execution_log_offset?: number
  dry_run_results?: object[]
  rolled_back_at?: string
  rolled_back_by?: string
  rollback_incomplete?: boolean
  rollback_not_reverted?: RollbackNotReverted | null
  error?: string
  /** ADR-010 §D6 — true when a pre-run ChannelPipelineSnapshot row exists. */
  has_snapshot?: boolean
  /** y3m6o.1 review Finding 3 — run mutated channel-profile membership non-reversibly. */
  has_non_reversible_profile_changes?: boolean
  /**
   * Heterogeneous run warnings persisted in the execution `warnings` column:
   * disabled-normalization-group (enhancedchannelmanager-e8p1h) AND
   * non_reversible-profile-change (y3m6o.1 review Blocker 3) share the column.
   */
  warnings?: (
    | {
        type?: 'disabled_normalization_group'
        rule_id: number
        rule_name: string
        disabled_groups: { id: number; name: string | null; missing: boolean }[]
      }
    | {
        type: 'non_reversible_profile_changes'
        count: number
        channel_ids: number[]
        message: string
      }
    | {
        /** GH #1018 — predicted (dry-run) pending-merge deferrals. */
        type: 'pending_merge_deferral_predicted'
        predicted: true
        stream_count: number
        action_count: number
        pending_merge_ids: number[]
        new_row_count: number
        message: string
      }
  )[]
  /** enhancedchannelmanager-7wuhd — pure-event_sync run flag. */
  is_event_sync?: boolean
  /** enhancedchannelmanager-7wuhd — structured per-rule event_sync counters. */
  event_sync_summary?: {
    rule_id: number | null
    rule_name?: string | null
    secondary_streams: number
    attached: number
    already_attached: number
    ambiguous_skipped: number
    unmatched: number
    parse_failed: number
    attach_errors: number
    review_enqueued?: number
    capped?: boolean
    cap_overage?: number
  }[]
  run_scope?: 'all' | 'single' | 'selected'
  selected_rule_integrity?: 'not_selected' | 'valid' | 'corrupt'
  selected_rule_ids?: number[]
  selected_rule_outcomes?: {
    rule_id: number
    rule_name: string
    rule_kind: 'standard' | 'event_sync'
    status:
      | 'pending'
      | 'running'
      | 'completed'
      | 'completed_with_errors'
      | 'skipped'
      | 'capped'
      | 'failed'
      | 'interrupted'
      | 'not_run'
      | 'abandoned'
    match_count?: number
    attach_count?: number
    error_count?: number
    skip_reason?: string
    cap_reason?: string
  }[]
}

export function createMockPopularityScore(overrides: Partial<MockPopularityScore> = {}): MockPopularityScore {
  const id = overrides.id ?? nextId()
  return {
    id,
    channel_id: overrides.channel_id ?? `channel-uuid-${id}`,
    channel_name: overrides.channel_name ?? `Channel ${id}`,
    score: overrides.score ?? 75.5,
    rank: overrides.rank ?? id,
    watch_count_7d: overrides.watch_count_7d ?? 100,
    watch_time_7d: overrides.watch_time_7d ?? 3600,
    unique_viewers_7d: overrides.unique_viewers_7d ?? 10,
    bandwidth_7d: overrides.bandwidth_7d ?? 1000000,
    trend: overrides.trend ?? 'stable',
    trend_percent: overrides.trend_percent ?? 0.0,
    previous_score: overrides.previous_score ?? null,
    previous_rank: overrides.previous_rank ?? null,
    calculated_at: overrides.calculated_at ?? new Date().toISOString(),
    created_at: overrides.created_at ?? new Date().toISOString(),
  }
}

// =============================================================================
// Mock Data Store
// =============================================================================

interface MockDataStore {
  channels: MockChannel[]
  channelGroups: MockChannelGroup[]
  streams: MockStream[]
  tasks: MockScheduledTask[]
  alertMethods: MockAlertMethod[]
  notifications: MockNotification[]
  popularityScores: MockPopularityScore[]
  channelPipelineRules: MockChannelPipelineRule[]
  channelPipelineExecutions: MockChannelPipelineExecution[]
  /** Circuit-breaker state (bd-fqur1). Default: not tripped. */
  circuitBreaker: { disabled: boolean; reason: 'abandoned_run' | null }
  settings: object
}

export const mockDataStore: MockDataStore = {
  channels: [],
  channelGroups: [],
  streams: [],
  tasks: [],
  alertMethods: [],
  notifications: [],
  popularityScores: [],
  channelPipelineRules: [],
  channelPipelineExecutions: [],
  circuitBreaker: { disabled: false, reason: null },
  settings: {
    configured: true,
    url: 'http://dispatcharr.test',
    theme: 'dark',
    ssrf_outbound_mode: 'lan_friendly',
    auto_rename_channel_number: false,
    show_stream_urls: true,
    hide_ungrouped_streams: true,
    hide_epg_urls: false,
    hide_m3u_urls: false,
    gracenote_conflict_mode: 'ask',
    epg_auto_match_threshold: 80,
    dedup_threshold: 0.80,
    dedup_m3u_toast_suppressed: false,
    // Emby integration (bd-8wc6q). Defaults disabled.
    emby_enabled: false,
    emby_base_url: '',
    emby_api_key_configured: false,
    include_channel_number_in_name: false,
    channel_number_separator: '-',
    remove_country_prefix: false,
    include_country_in_name: false,
    country_separator: '|',
    timezone_preference: 'both',
    default_channel_profile_ids: [],
    custom_network_prefixes: [],
    stream_sort_priority: ['resolution', 'bitrate', 'framerate', 'm3u_priority', 'audio_channels', 'custom_streams'],
    stream_sort_enabled: { resolution: true, bitrate: true, framerate: true, m3u_priority: false, audio_channels: false, custom_streams: false },
    m3u_account_priorities: {},
    deprioritize_failed_streams: true,
    deprioritize_black_screen: true,
    deprioritize_low_fps: true,
    hide_auto_sync_groups: false,
    frontend_log_level: 'INFO',
  },
}

/**
 * Reset the mock data store to initial state
 */
export function resetMockDataStore(): void {
  mockDataStore.channels = []
  mockDataStore.channelGroups = []
  mockDataStore.streams = []
  mockDataStore.tasks = []
  mockDataStore.alertMethods = []
  mockDataStore.notifications = []
  mockDataStore.popularityScores = []
  mockDataStore.channelPipelineRules = []
  mockDataStore.channelPipelineExecutions = []
  mockDataStore.circuitBreaker = { disabled: false, reason: null }
  resetIdCounter()
}

// =============================================================================
// Request Handlers
// =============================================================================

export const handlers = [
  http.post('/api/normalization/mappings/resolve', async ({ request }) => {
    const { texts } = await request.json() as { texts: string[] };
    return HttpResponse.json({ results: [...new Set(texts)].map(original => ({ original, preferred_name: null })) });
  }),
  // -------------------------------------------------------------------------
  // Auth (no-auth mode — tests run with require_auth=false so no user is needed)
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/auth/status`, () => {
    return HttpResponse.json({
      require_auth: false,
      setup_complete: true,
      dispatcharr_enabled: false,
    })
  }),

  http.get(`${API_BASE}/auth/me`, () => {
    // Return 401 — unauthenticated in no-auth mode tests
    return HttpResponse.json({ detail: 'Not authenticated' }, { status: 401 })
  }),

  // ── Normalization (required by RuleBuilder, which is lazy-loaded in ChannelPipelineTab) ──

  http.get(`${API_BASE}/normalization/rules`, () => {
    return HttpResponse.json({ groups: [] })
  }),

  // -------------------------------------------------------------------------
  // Health & Settings
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/health`, () => {
    return HttpResponse.json({
      status: 'healthy',
      service: 'Enhanced Channel Manager',
      version: '0.8.2-test',
      release_channel: 'stable',
    })
  }),

  http.get(`${API_BASE}/settings`, () => {
    return HttpResponse.json(mockDataStore.settings)
  }),

  http.put(`${API_BASE}/settings`, async ({ request }) => {
    const updates = await request.json() as object
    Object.assign(mockDataStore.settings, updates)
    return HttpResponse.json(mockDataStore.settings)
  }),

  // -------------------------------------------------------------------------
  // Channels
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/channels`, ({ request }) => {
    const url = new URL(request.url)
    const page = parseInt(url.searchParams.get('page') ?? '1')
    const pageSize = parseInt(url.searchParams.get('page_size') ?? '100')
    const search = url.searchParams.get('search')

    let results = mockDataStore.channels
    if (search) {
      results = results.filter(c => c.name.toLowerCase().includes(search.toLowerCase()))
    }

    const start = (page - 1) * pageSize
    const paginatedResults = results.slice(start, start + pageSize)
    const totalPages = Math.ceil(results.length / pageSize) || 1

    return HttpResponse.json({
      count: results.length,
      page,
      page_size: pageSize,
      total_pages: totalPages,
      next: start + pageSize < results.length ? `${API_BASE}/channels?page=${page + 1}` : null,
      previous: page > 1 ? `${API_BASE}/channels?page=${page - 1}` : null,
      results: paginatedResults,
    })
  }),

  http.get(`${API_BASE}/providers`, () => {
    // Channel Pipeline condition UI fetches provider list for dropdowns.
    const providers: MockProvider[] = [
      { id: 1, name: 'Test Provider 1' },
      { id: 2, name: 'Test Provider 2' },
    ]
    return HttpResponse.json(providers)
  }),

  http.get(`${API_BASE}/providers/group-settings`, () => {
    // Event Sync editor fetches live auto-sync status per group (ti939.1.5).
    // Empty by default; tests stub richer settings via server.use().
    return HttpResponse.json({})
  }),

  http.get(`${API_BASE}/providers/group-settings/by-provider`, () => {
    // Event Sync provider-scoped group picker fetches (provider, group)
    // junction rows (bead 38dzi). Empty by default; tests stub rows via
    // server.use().
    return HttpResponse.json([])
  }),

  http.get(`${API_BASE}/dummy-epg/profiles`, () => {
    // Event Sync editor's dummy EPG profile picker (ti939.3.3).
    // Empty by default; tests stub profiles via server.use().
    return HttpResponse.json([])
  }),

  http.get(`${API_BASE}/channels/:id`, ({ params }) => {
    const channel = mockDataStore.channels.find(c => c.id === Number(params.id))
    if (!channel) {
      return new HttpResponse(null, { status: 404 })
    }
    return HttpResponse.json(channel)
  }),

  http.post(`${API_BASE}/channels`, async ({ request }) => {
    const data = await request.json() as Partial<MockChannel>
    const channel = createMockChannel(data)
    mockDataStore.channels.push(channel)
    return HttpResponse.json(channel, { status: 201 })
  }),

  http.patch(`${API_BASE}/channels/:id`, async ({ params, request }) => {
    const channel = mockDataStore.channels.find(c => c.id === Number(params.id))
    if (!channel) {
      return new HttpResponse(null, { status: 404 })
    }
    const updates = await request.json() as Partial<MockChannel>
    Object.assign(channel, updates)
    return HttpResponse.json(channel)
  }),

  http.delete(`${API_BASE}/channels/:id`, ({ params }) => {
    const index = mockDataStore.channels.findIndex(c => c.id === Number(params.id))
    if (index === -1) {
      return new HttpResponse(null, { status: 404 })
    }
    mockDataStore.channels.splice(index, 1)
    return new HttpResponse(null, { status: 204 })
  }),

  // -------------------------------------------------------------------------
  // Channel Groups
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/channel-groups`, () => {
    return HttpResponse.json(mockDataStore.channelGroups)
  }),

  http.post(`${API_BASE}/channel-groups`, async ({ request }) => {
    const data = await request.json() as Partial<MockChannelGroup>
    const group = createMockChannelGroup(data)
    mockDataStore.channelGroups.push(group)
    return HttpResponse.json(group, { status: 201 })
  }),

  http.delete(`${API_BASE}/channel-groups/:id`, ({ params }) => {
    const index = mockDataStore.channelGroups.findIndex(g => g.id === Number(params.id))
    if (index === -1) {
      return new HttpResponse(null, { status: 404 })
    }
    mockDataStore.channelGroups.splice(index, 1)
    return new HttpResponse(null, { status: 204 })
  }),

  // -------------------------------------------------------------------------
  // Streams
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/streams`, ({ request }) => {
    const url = new URL(request.url)
    const page = parseInt(url.searchParams.get('page') ?? '1')
    const pageSize = parseInt(url.searchParams.get('page_size') ?? '100')
    const search = url.searchParams.get('search')
    const channelGroup = url.searchParams.get('channel_group_name')
    const m3uAccount = url.searchParams.get('m3u_account')

    let results = mockDataStore.streams
    if (search) {
      results = results.filter(s => s.name.toLowerCase().includes(search.toLowerCase()))
    }
    if (channelGroup) {
      results = results.filter(s => s.channel_group_name === channelGroup)
    }
    if (m3uAccount) {
      results = results.filter(s => s.m3u_account === parseInt(m3uAccount))
    }

    const start = (page - 1) * pageSize
    const paginatedResults = results.slice(start, start + pageSize)

    return HttpResponse.json({
      count: results.length,
      next: start + pageSize < results.length ? `${API_BASE}/streams?page=${page + 1}` : null,
      previous: page > 1 ? `${API_BASE}/streams?page=${page - 1}` : null,
      results: paginatedResults,
    })
  }),

  http.get(`${API_BASE}/stream-groups`, () => {
    // Derive stream group info from streams in the store
    const groupMap = new Map<string, number>()
    for (const stream of mockDataStore.streams) {
      const groupName = stream.channel_group_name ?? 'Ungrouped'
      groupMap.set(groupName, (groupMap.get(groupName) ?? 0) + 1)
    }
    const groups = Array.from(groupMap.entries()).map(([name, count]) => ({
      name,
      count,
    }))
    return HttpResponse.json(groups)
  }),

  // -------------------------------------------------------------------------
  // Scheduled Tasks
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/tasks`, () => {
    return HttpResponse.json(mockDataStore.tasks)
  }),

  http.get(`${API_BASE}/tasks/:taskId`, ({ params }) => {
    const task = mockDataStore.tasks.find(t => t.task_id === params.taskId)
    if (!task) {
      return new HttpResponse(null, { status: 404 })
    }
    return HttpResponse.json(task)
  }),

  http.patch(`${API_BASE}/tasks/:taskId`, async ({ params, request }) => {
    const task = mockDataStore.tasks.find(t => t.task_id === params.taskId)
    if (!task) {
      return new HttpResponse(null, { status: 404 })
    }
    const updates = await request.json() as Partial<MockScheduledTask>
    Object.assign(task, updates, { updated_at: new Date().toISOString() })
    return HttpResponse.json(task)
  }),

  http.post(`${API_BASE}/tasks/:taskId/run`, ({ params }) => {
    const task = mockDataStore.tasks.find(t => t.task_id === params.taskId)
    if (!task) {
      return new HttpResponse(null, { status: 404 })
    }
    return HttpResponse.json({ success: true, message: 'Task started' })
  }),

  // -------------------------------------------------------------------------
  // Alert Methods
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/alert-methods`, () => {
    return HttpResponse.json(mockDataStore.alertMethods)
  }),

  http.get(`${API_BASE}/alert-methods/:id`, ({ params }) => {
    const method = mockDataStore.alertMethods.find(m => m.id === Number(params.id))
    if (!method) {
      return new HttpResponse(null, { status: 404 })
    }
    return HttpResponse.json(method)
  }),

  http.post(`${API_BASE}/alert-methods`, async ({ request }) => {
    const data = await request.json() as Partial<MockAlertMethod>
    const method = createMockAlertMethod(data)
    mockDataStore.alertMethods.push(method)
    return HttpResponse.json(method, { status: 201 })
  }),

  http.patch(`${API_BASE}/alert-methods/:id`, async ({ params, request }) => {
    const method = mockDataStore.alertMethods.find(m => m.id === Number(params.id))
    if (!method) {
      return new HttpResponse(null, { status: 404 })
    }
    const updates = await request.json() as Partial<MockAlertMethod>
    Object.assign(method, updates, { updated_at: new Date().toISOString() })
    return HttpResponse.json(method)
  }),

  http.delete(`${API_BASE}/alert-methods/:id`, ({ params }) => {
    const index = mockDataStore.alertMethods.findIndex(m => m.id === Number(params.id))
    if (index === -1) {
      return new HttpResponse(null, { status: 404 })
    }
    mockDataStore.alertMethods.splice(index, 1)
    return new HttpResponse(null, { status: 204 })
  }),

  http.post(`${API_BASE}/alert-methods/:id/test`, ({ params }) => {
    const method = mockDataStore.alertMethods.find(m => m.id === Number(params.id))
    if (!method) {
      return new HttpResponse(null, { status: 404 })
    }
    return HttpResponse.json({ success: true, message: 'Test notification sent' })
  }),

  // -------------------------------------------------------------------------
  // Notifications
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/notifications`, () => {
    return HttpResponse.json(mockDataStore.notifications)
  }),

  http.get(`${API_BASE}/notifications/unread-count`, () => {
    const unreadCount = mockDataStore.notifications.filter(n => !n.read).length
    return HttpResponse.json({ count: unreadCount })
  }),

  http.patch(`${API_BASE}/notifications/:id/read`, ({ params }) => {
    const notification = mockDataStore.notifications.find(n => n.id === Number(params.id))
    if (!notification) {
      return new HttpResponse(null, { status: 404 })
    }
    notification.read = true
    notification.read_at = new Date().toISOString()
    return HttpResponse.json(notification)
  }),

  http.post(`${API_BASE}/notifications/mark-all-read`, () => {
    const now = new Date().toISOString()
    mockDataStore.notifications.forEach(n => {
      n.read = true
      n.read_at = now
    })
    return HttpResponse.json({ success: true })
  }),

  // -------------------------------------------------------------------------
  // Stream Stats - Compute Sort
  // -------------------------------------------------------------------------

  http.post(`${API_BASE}/stream-stats/compute-sort`, async ({ request }) => {
    const body = await request.json() as { channels: { channel_id: number; stream_ids: number[] }[]; mode?: string }
    const results = body.channels.map((ch) => ({
      channel_id: ch.channel_id,
      sorted_stream_ids: [...ch.stream_ids].reverse(),
      changed: true,
    }))
    return HttpResponse.json({ results })
  }),

  // -------------------------------------------------------------------------
  // Enhanced Stats (v0.11.0)
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/stats/bandwidth`, () => {
    return HttpResponse.json({
      today: 1000000000,
      this_week: 5000000000,
      this_month: 20000000000,
      this_year: 100000000000,
      today_in: 400000000,
      today_out: 600000000,
      week_in: 2000000000,
      week_out: 3000000000,
      month_in: 8000000000,
      month_out: 12000000000,
      year_in: 40000000000,
      year_out: 60000000000,
      daily_history: [],
    })
  }),

  http.get(`${API_BASE}/stats/unique-viewers`, ({ request }) => {
    const url = new URL(request.url)
    const days = parseInt(url.searchParams.get('days') ?? '7')
    return HttpResponse.json({
      period_days: days,
      total_unique_viewers: 150,
      today_unique_viewers: 25,
      total_connections: 500,
      avg_watch_seconds: 1800,
      top_viewer_ip: '192.168.1.100',
    })
  }),

  http.get(`${API_BASE}/stats/channel-bandwidth`, ({ request }) => {
    const url = new URL(request.url)
    const limit = parseInt(url.searchParams.get('limit') ?? '20')
    const results = mockDataStore.channels.slice(0, limit).map((ch, idx) => ({
      channel_id: ch.uuid,
      channel_name: ch.name,
      total_bytes: 1000000000 - idx * 100000000,
      total_connections: 100 - idx * 10,
      total_watch_seconds: 36000 - idx * 1000,
      avg_bytes_per_connection: 10000000,
    }))
    return HttpResponse.json(results)
  }),

  http.get(`${API_BASE}/stats/unique-viewers-by-channel`, ({ request }) => {
    const url = new URL(request.url)
    const limit = parseInt(url.searchParams.get('limit') ?? '20')
    const results = mockDataStore.channels.slice(0, limit).map((ch, idx) => ({
      channel_id: ch.uuid,
      channel_name: ch.name,
      unique_viewers: 50 - idx * 5,
      total_connections: 100 - idx * 10,
      total_watch_seconds: 36000 - idx * 1000,
    }))
    return HttpResponse.json(results)
  }),

  // -------------------------------------------------------------------------
  // Popularity (v0.11.0)
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/stats/popularity/rankings`, ({ request }) => {
    const url = new URL(request.url)
    const limit = parseInt(url.searchParams.get('limit') ?? '50')
    const offset = parseInt(url.searchParams.get('offset') ?? '0')
    const paginatedResults = mockDataStore.popularityScores.slice(offset, offset + limit)
    return HttpResponse.json({
      total: mockDataStore.popularityScores.length,
      rankings: paginatedResults,
    })
  }),

  http.get(`${API_BASE}/stats/popularity/channel/:channelId`, ({ params }) => {
    const score = mockDataStore.popularityScores.find(s => s.channel_id === params.channelId)
    if (!score) {
      return HttpResponse.json({ detail: 'Channel not found' }, { status: 404 })
    }
    return HttpResponse.json(score)
  }),

  http.get(`${API_BASE}/stats/popularity/trending`, ({ request }) => {
    const url = new URL(request.url)
    const direction = url.searchParams.get('direction') ?? 'up'
    const limit = parseInt(url.searchParams.get('limit') ?? '10')
    const filtered = mockDataStore.popularityScores
      .filter(s => s.trend === direction)
      .sort((a, b) => Math.abs(b.trend_percent) - Math.abs(a.trend_percent))
      .slice(0, limit)
    return HttpResponse.json(filtered)
  }),

  http.post(`${API_BASE}/stats/popularity/calculate`, () => {
    return HttpResponse.json({
      channels_scored: mockDataStore.channels.length,
      channels_updated: Math.floor(mockDataStore.channels.length * 0.7),
      channels_created: Math.ceil(mockDataStore.channels.length * 0.3),
      top_channels: mockDataStore.popularityScores.slice(0, 5).map(s => ({
        channel_id: s.channel_id,
        channel_name: s.channel_name,
        score: s.score,
      })),
    })
  }),

  // -------------------------------------------------------------------------
  // Channel Pipeline Rules
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/channel-pipeline/rules`, () => {
    return HttpResponse.json({ rules: mockDataStore.channelPipelineRules })
  }),

  http.post(`${API_BASE}/channel-pipeline/rules`, async ({ request }) => {
    const data = await request.json() as object
    const newRule = createMockChannelPipelineRule(data as Partial<MockChannelPipelineRule>)
    mockDataStore.channelPipelineRules.push(newRule)
    return HttpResponse.json(newRule, { status: 201 })
  }),

  // Bulk reorder (GH #755). Body is a bare JSON array of rule IDs in their new
  // order; the server assigns each listed rule a priority equal to its index
  // and leaves rules outside the list untouched.
  http.post(`${API_BASE}/channel-pipeline/rules/reorder`, async ({ request }) => {
    const ruleIds = await request.json() as number[]
    ruleIds.forEach((id, index) => {
      const rule = mockDataStore.channelPipelineRules.find(r => r.id === id)
      if (rule) rule.priority = index
    })
    return HttpResponse.json({ status: 'reordered', rule_ids: ruleIds })
  }),

  http.get(`${API_BASE}/channel-pipeline/rules/:id`, ({ params }) => {
    const id = parseInt(params.id as string)
    const rule = mockDataStore.channelPipelineRules.find(r => r.id === id)
    if (!rule) {
      return HttpResponse.json(
        { detail: 'Rule not found' },
        { status: 404 }
      )
    }
    return HttpResponse.json(rule)
  }),

  http.put(`${API_BASE}/channel-pipeline/rules/:id`, async ({ params, request }) => {
    const id = parseInt(params.id as string)
    const updates = await request.json() as object
    const index = mockDataStore.channelPipelineRules.findIndex(r => r.id === id)
    if (index === -1) {
      return HttpResponse.json(
        { detail: 'Rule not found' },
        { status: 404 }
      )
    }
    mockDataStore.channelPipelineRules[index] = {
      ...mockDataStore.channelPipelineRules[index],
      ...updates,
      updated_at: new Date().toISOString(),
    }
    return HttpResponse.json(mockDataStore.channelPipelineRules[index])
  }),

  http.delete(`${API_BASE}/channel-pipeline/rules/:id`, ({ params }) => {
    const id = parseInt(params.id as string)
    const index = mockDataStore.channelPipelineRules.findIndex(r => r.id === id)
    if (index === -1) {
      return HttpResponse.json(
        { detail: 'Rule not found' },
        { status: 404 }
      )
    }
    mockDataStore.channelPipelineRules.splice(index, 1)
    return HttpResponse.json({ status: 'deleted' })
  }),

  http.post(`${API_BASE}/channel-pipeline/rules/:id/toggle`, ({ params }) => {
    const id = parseInt(params.id as string)
    const rule = mockDataStore.channelPipelineRules.find(r => r.id === id)
    if (!rule) {
      return HttpResponse.json({ detail: 'Rule not found' }, { status: 404 })
    }
    rule.enabled = !rule.enabled
    rule.updated_at = new Date().toISOString()
    return HttpResponse.json(rule)
  }),

  http.post(`${API_BASE}/channel-pipeline/rules/:id/duplicate`, ({ params }) => {
    const id = parseInt(params.id as string)
    const rule = mockDataStore.channelPipelineRules.find(r => r.id === id)
    if (!rule) {
      return HttpResponse.json({ detail: 'Rule not found' }, { status: 404 })
    }
    const newRule = createMockChannelPipelineRule({
      ...rule,
      id: undefined,
      name: `${rule.name} (Copy)`,
    })
    mockDataStore.channelPipelineRules.push(newRule)
    return HttpResponse.json(newRule, { status: 201 })
  }),

  // -------------------------------------------------------------------------
  // Channel Pipeline Validation & Schema
  // -------------------------------------------------------------------------

  http.post(`${API_BASE}/channel-pipeline/validate`, async ({ request }) => {
    const data = await request.json() as { conditions: object[]; actions: object[] }
    const errors: string[] = []
    if (!data.conditions || data.conditions.length === 0) {
      errors.push('At least one condition is required')
    }
    if (!data.actions || data.actions.length === 0) {
      errors.push('At least one action is required')
    }
    return HttpResponse.json({
      valid: errors.length === 0,
      errors,
    })
  }),

  // Advisory rule analyzer for an UNSAVED rule body (bd-m1s38.2). Returns a
  // clean (no-findings) result by default; specs override with server.use(...)
  // to assert chip rendering. Advisory only — never gates a save.
  http.post(`${API_BASE}/channel-pipeline/rules/analyze-body`, async () => {
    return HttpResponse.json({
      rules: [{ rule_id: null, rule_name: '', findings: [] }],
      summary: { error: 0, warning: 0, info: 0 },
    })
  }),

  http.get(`${API_BASE}/channel-pipeline/schema/conditions`, () => {
    return HttpResponse.json({
      conditions: [
        { type: 'stream_name_contains', label: 'Stream Name Contains', description: 'Match streams whose name contains a substring', category: 'stream', value_type: 'string', supports_negate: true, supports_case_sensitive: true },
        { type: 'stream_name_matches', label: 'Stream Name Matches', description: 'Match streams whose name matches a regex pattern', category: 'stream', value_type: 'regex', supports_negate: true },
        { type: 'stream_group_matches', label: 'Stream Group Matches', description: 'Match streams in a specific group', category: 'stream', value_type: 'string' },
        { type: 'always', label: 'Always', description: 'Always matches', category: 'special', value_type: 'none' },
        { type: 'never', label: 'Never', description: 'Never matches', category: 'special', value_type: 'none' },
        { type: 'and', label: 'All Of (AND)', description: 'All sub-conditions must match', category: 'logical', value_type: 'none' },
        { type: 'or', label: 'Any Of (OR)', description: 'Any sub-condition must match', category: 'logical', value_type: 'none' },
        { type: 'not', label: 'Not', description: 'Negate a condition', category: 'logical', value_type: 'none' },
      ],
    })
  }),

  http.get(`${API_BASE}/channel-pipeline/schema/actions`, () => {
    return HttpResponse.json({
      actions: [
        { type: 'create_channel', label: 'Create Channel', description: 'Create a new channel from the stream', category: 'creation', params: [{ name: 'name_template', label: 'Name Template', type: 'template', required: true, placeholder: '{stream_name}' }] },
        { type: 'create_group', label: 'Create Group', description: 'Create a new channel group', category: 'creation', params: [{ name: 'name_template', label: 'Group Name', type: 'template', required: true }] },
        { type: 'merge_streams', label: 'Merge Streams', description: 'Merge stream into an existing channel', category: 'creation', params: [{ name: 'target', label: 'Target', type: 'select', options: [{ value: 'auto', label: 'Auto-detect' }] }] },
        { type: 'skip', label: 'Skip', description: 'Skip this stream', category: 'control', params: [] },
        { type: 'stop_processing', label: 'Stop Processing', description: 'Stop processing further rules', category: 'control', params: [] },
      ],
    })
  }),

  http.get(`${API_BASE}/channel-pipeline/schema/template-variables`, () => {
    return HttpResponse.json({
      variables: [
        { name: '{stream_name}', description: 'The original stream name', example: 'ESPN HD' },
        { name: '{stream_group}', description: 'The stream group name', example: 'Sports' },
        { name: '{quality}', description: 'Detected quality label', example: 'HD' },
        { name: '{quality_raw}', description: 'Raw quality string', example: '1080p' },
        { name: '{provider}', description: 'M3U provider name', example: 'Provider A' },
        { name: '{tvg_id}', description: 'TVG ID from the stream', example: 'ESPN.us' },
        { name: '{normalized_name}', description: 'Cleaned/normalized stream name', example: 'ESPN' },
      ],
    })
  }),

  // -------------------------------------------------------------------------
  // Channel Pipeline Executions
  // -------------------------------------------------------------------------

  http.get(`${API_BASE}/channel-pipeline/executions`, ({ request }) => {
    const url = new URL(request.url)
    const limit = parseInt(url.searchParams.get('limit') ?? '20')
    const offset = parseInt(url.searchParams.get('offset') ?? '0')
    const statusFilter = url.searchParams.get('status')
    let filtered = mockDataStore.channelPipelineExecutions
    if (statusFilter) {
      filtered = filtered.filter(e => e.status === statusFilter)
    }
    const paginatedResults = filtered.slice(offset, offset + limit)
    return HttpResponse.json({
      executions: paginatedResults,
      total: filtered.length,
    })
  }),

  http.get(`${API_BASE}/channel-pipeline/executions/:id`, ({ params }) => {
    const id = parseInt(params.id as string)
    const execution = mockDataStore.channelPipelineExecutions.find(e => e.id === id)
    if (!execution) {
      return HttpResponse.json(
        { detail: 'Execution not found' },
        { status: 404 }
      )
    }
    return HttpResponse.json(execution)
  }),

  http.post(`${API_BASE}/channel-pipeline/run`, async ({ request }) => {
    // bd-enfsy: 202 + poll background-task pattern. We mirror the backend by
    // creating an execution with status='completed' immediately (so the
    // poller's first GET sees a terminal status — the fastest possible
    // poll path) and returning 202 + execution_id.
    const data = await request.json() as { dry_run?: boolean; rule_ids?: number[] }
    const dryRun = data.dry_run ?? false
    const execution = createMockChannelPipelineExecution({
      mode: dryRun ? 'dry_run' : 'execute',
      triggered_by: 'manual',
      status: 'completed',
      channels_created: dryRun ? 0 : 3,
      streams_matched: 5,
      streams_evaluated: 100,
    })
    // Always store so the GET /executions/{id} poll target can find it.
    mockDataStore.channelPipelineExecutions.unshift(execution)
    return HttpResponse.json(
      {
        execution_id: execution.id,
        status: 'running',
        message: 'Pipeline started; poll /api/channel-pipeline/executions/{id} for status',
      },
      { status: 202 }
    )
  }),

  http.post(`${API_BASE}/channel-pipeline/run-selected`, async ({ request }) => {
    const body = await request.json() as { dry_run?: boolean; rule_ids?: number[] }
    const outcomes = (body.rule_ids ?? []).map(ruleId => {
      const rule = mockDataStore.channelPipelineRules.find(item => item.id === ruleId)
      return {
        rule_id: ruleId,
        rule_name: rule?.name ?? `Rule ${ruleId}`,
        rule_kind: rule?.event_sync_config ? 'event_sync' as const : 'standard' as const,
        status: 'completed' as const,
        match_count: 0,
        error_count: 0,
      }
    })
    const execution = createMockChannelPipelineExecution({
      mode: body.dry_run ? 'dry_run' : 'execute',
      status: 'completed',
      run_scope: 'selected',
      selected_rule_integrity: 'valid',
      selected_rule_ids: body.rule_ids ?? [],
      selected_rule_outcomes: outcomes,
    })
    mockDataStore.channelPipelineExecutions.unshift(execution)
    return HttpResponse.json(
      { execution_id: execution.id, status: 'running', message: 'started' },
      { status: 202 },
    )
  }),

  http.post(`${API_BASE}/channel-pipeline/rules/:ruleId/run`, async ({ params, request }) => {
    // bd-enfsy: 202 + poll for the per-rule run too.
    const ruleId = parseInt(params.ruleId as string)
    const url = new URL(request.url)
    const dryRun = url.searchParams.get('dry_run') === 'true'
    const execution = createMockChannelPipelineExecution({
      mode: dryRun ? 'dry_run' : 'execute',
      triggered_by: 'manual',
      status: 'completed',
      channels_created: dryRun ? 0 : 1,
      streams_matched: 1,
      streams_evaluated: 5,
    })
    mockDataStore.channelPipelineExecutions.unshift(execution)
    return HttpResponse.json(
      {
        execution_id: execution.id,
        status: 'running',
        rule_id: ruleId,
        message: 'Rule run started; poll /api/channel-pipeline/executions/{id} for status',
      },
      { status: 202 }
    )
  }),

  // Bead hjtln.30: the read-only rollback preview. Nothing to warn about by
  // default; tests that need overwrites override this handler.
  http.get(`${API_BASE}/channel-pipeline/executions/:id/rollback-preview`, ({ params }) => {
    const id = parseInt(params.id as string)
    const execution = mockDataStore.channelPipelineExecutions.find(e => e.id === id)
    if (!execution) {
      return HttpResponse.json({ detail: 'Execution not found' }, { status: 404 })
    }
    return HttpResponse.json({
      success: true,
      execution_id: id,
      field_restores_checked: false,
      overwritten_field_changes: [],
      skipped_field_restores: [],
      stream_list_changes: [],
      number_collisions: [],
      number_collisions_checked: false,
    })
  }),

  http.post(`${API_BASE}/channel-pipeline/executions/:id/rollback`, ({ params }) => {
    const id = parseInt(params.id as string)
    const execution = mockDataStore.channelPipelineExecutions.find(e => e.id === id)
    if (!execution) {
      return HttpResponse.json(
        { detail: 'Execution not found' },
        { status: 404 }
      )
    }
    // Cannot rollback dry_run executions
    if (execution.mode === 'dry_run') {
      return HttpResponse.json(
        { detail: 'Cannot rollback a dry-run execution' },
        { status: 400 }
      )
    }
    // Cannot rollback already rolled-back executions
    if (execution.status === 'rolled_back') {
      return HttpResponse.json(
        { detail: 'Execution has already been rolled back' },
        { status: 400 }
      )
    }
    // Cannot rollback running executions
    if (execution.status === 'running') {
      return HttpResponse.json(
        { detail: 'Cannot rollback a running execution' },
        { status: 400 }
      )
    }
    execution.status = 'rolled_back'
    execution.rolled_back_at = new Date().toISOString()
    return HttpResponse.json({
      success: true,
      entities_removed: execution.channels_created,
      entities_restored: 0,
    })
  }),

  // Snapshot-restore endpoint (ADR-010 §D8, uc51o.7).
  // Returns removed_channels / restored_channels counts + failed_channels list.
  http.post(`${API_BASE}/channel-pipeline/executions/:id/restore-snapshot`, ({ params, request }) => {
    const id = parseInt(params.id as string)
    const url = new URL(request.url)
    const confirm = url.searchParams.get('confirm') === 'true'

    if (!confirm) {
      return HttpResponse.json(
        { detail: 'Restore requires confirm=true' },
        { status: 400 }
      )
    }

    const execution = mockDataStore.channelPipelineExecutions.find(e => e.id === id)
    if (!execution) {
      return HttpResponse.json(
        { detail: 'Execution not found' },
        { status: 404 }
      )
    }
    if (!execution.has_snapshot) {
      return HttpResponse.json(
        { detail: 'No snapshot for this execution (use /rollback instead)' },
        { status: 404 }
      )
    }
    if (execution.mode === 'dry_run') {
      return HttpResponse.json(
        { detail: 'Cannot restore a dry-run execution' },
        { status: 400 }
      )
    }
    if (execution.status === 'rolled_back') {
      return HttpResponse.json(
        { detail: 'Execution has already been reverted' },
        { status: 400 }
      )
    }

    execution.status = 'rolled_back'
    execution.rolled_back_at = new Date().toISOString()
    return HttpResponse.json({
      success: true,
      removed_channels: execution.channels_created,
      restored_channels: 10,
      failed_channels: [],
    })
  }),

  // ── Circuit breaker (bd-fqur1) ──

  http.get(`${API_BASE}/channel-pipeline/circuit-breaker`, () => {
    return HttpResponse.json(mockDataStore.circuitBreaker)
  }),

  http.post(`${API_BASE}/channel-pipeline/reset-circuit-breaker`, () => {
    const was_disabled = mockDataStore.circuitBreaker.disabled
    mockDataStore.circuitBreaker = { disabled: false, reason: null }
    return HttpResponse.json({ success: true, was_disabled, disabled: false })
  }),

  http.get(`${API_BASE}/channel-pipeline/export/yaml`, () => {
    // exportChannelPipelineRulesYAML uses fetchText, so return plain text
    return new HttpResponse('rules:\n  - name: Test Rule\n    enabled: true\n', {
      headers: { 'Content-Type': 'text/plain' },
    })
  }),

  http.post(`${API_BASE}/channel-pipeline/import/yaml`, async () => {
    // Simulate importing 1 rule
    const newRule = createMockChannelPipelineRule({ name: 'Imported Rule' })
    mockDataStore.channelPipelineRules.push(newRule)
    return HttpResponse.json({
      success: true,
      imported: [{ name: 'Imported Rule', action: 'created' }],
      errors: [],
    })
  }),

  // ── Backup & Restore ──

  http.get(`${API_BASE}/backup/create`, () => {
    return new HttpResponse(new Blob(['mock-zip'], { type: 'application/zip' }), {
      headers: {
        'Content-Disposition': 'attachment; filename="ecm-backup-2026-01-01.zip"',
        'Content-Type': 'application/zip',
      },
    })
  }),

  http.get(`${API_BASE}/backup/export`, () => {
    return new HttpResponse('ecm_export:\n  version: 0.16.0\nsettings: {}\n', {
      headers: {
        'Content-Disposition': 'attachment; filename="ecm-export-2026-01-01.yaml"',
        'Content-Type': 'text/yaml',
      },
    })
  }),

  http.post(`${API_BASE}/backup/validate`, () => {
    return HttpResponse.json({
      valid: true,
      version: '0.16.0',
      exported_at: '2026-01-01T00:00:00+00:00',
      sections: [
        { key: 'settings', label: 'Settings', item_count: 10, available: true },
        { key: 'scheduled_tasks', label: 'Task Settings & Alerts', item_count: 3, available: true },
        { key: 'tag_groups', label: 'Tag Groups', item_count: 2, available: true },
        { key: 'ffmpeg_profiles', label: 'FFmpeg Profiles', item_count: 0, available: false },
      ],
    })
  }),

  http.post(`${API_BASE}/backup/restore`, () => {
    return HttpResponse.json({
      status: 'ok',
      backup_version: '0.16.0',
      backup_date: '2026-01-01T00:00:00+00:00',
      restored_files: ['settings.json', 'journal.db'],
    })
  }),

  http.post(`${API_BASE}/backup/restore-yaml`, () => {
    return HttpResponse.json({
      success: true,
      sections_restored: ['settings', 'scheduled_tasks', 'tag_groups'],
      sections_failed: [],
      warnings: [],
      errors: [],
    })
  }),

  http.post(`${API_BASE}/backup/restore-initial`, () => {
    return HttpResponse.json({
      status: 'ok',
      backup_version: '0.16.0',
      backup_date: '2026-01-01T00:00:00+00:00',
      restored_files: ['settings.json', 'journal.db'],
    })
  }),

  // ==========================================================================
  // Dummy EPG — /api/dummy-epg/preview (subset used by the modal)
  // ==========================================================================

  http.post(`${API_BASE}/dummy-epg/preview`, async ({ request }) => {
    const body = (await request.json()) as {
      sample_name: string
      title_template?: string
      description_template?: string
      include_trace?: boolean
    }
    const rendered = {
      title: body.title_template ?? body.sample_name,
      description: body.description_template ?? '',
      upcoming_title: '',
      upcoming_description: '',
      ended_title: '',
      ended_description: '',
      fallback_title: '',
      fallback_description: '',
      channel_logo_url: '',
      program_poster_url: '',
    }
    const response: Record<string, unknown> = {
      original_name: body.sample_name,
      substituted_name: body.sample_name,
      substitution_steps: [],
      matched: true,
      matched_variant: null,
      groups: { name: body.sample_name },
      time_variables: null,
      rendered,
    }
    if (body.include_trace) {
      response.traces = {
        title_template: body.title_template
          ? [{ kind: 'literal', text: rendered.title }]
          : [],
      }
    }
    return HttpResponse.json(response)
  }),
]

/**
 * TypeScript types for the Channel Pipeline.
 *
 * These types mirror the backend schema and are used throughout the frontend
 * for type safety when working with channel pipeline rules, conditions, and actions.
 */
import type { EventSyncConfig, EventSyncCleanupSummary } from './eventSync';

// =============================================================================
// Condition Types
// =============================================================================

/**
 * Available condition types that can be evaluated against streams.
 */
export type ConditionType =
  // Stream metadata conditions
  | 'stream_name_matches'
  | 'stream_name_contains'
  | 'stream_group_contains'
  | 'stream_group_matches'
  | 'stream_group_is'
  | 'tvg_id_exists'
  | 'tvg_id_matches'
  | 'logo_exists'
  | 'provider_is'
  | 'quality_min'
  | 'quality_max'
  | 'codec_is'
  | 'has_audio_tracks'
  // Channel conditions
  | 'has_channel'
  | 'channel_exists_with_name'
  | 'channel_exists_matching'
  | 'channel_in_group'
  | 'channel_has_streams'
  | 'normalized_name_in_group'
  | 'normalized_name_not_in_group'
  | 'normalized_name_exists'
  | 'normalized_name_not_exists'
  // Logical operators
  | 'and'
  | 'or'
  | 'not'
  // Special
  | 'always'
  | 'never';

/**
 * A condition to evaluate against a stream.
 */
export interface Condition {
  type: ConditionType;
  value?: string | number | boolean | string[] | number[];
  conditions?: Condition[]; // For AND/OR/NOT operators (legacy)
  connector?: 'and' | 'or'; // How this condition relates to the previous one
  case_sensitive?: boolean;
  negate?: boolean;
}

/**
 * Schema definition for a condition type (for UI generation).
 */
export interface ConditionSchema {
  type: ConditionType;
  label: string;
  description: string;
  category: 'stream' | 'channel' | 'logical' | 'special';
  value_type: 'string' | 'number' | 'boolean' | 'regex' | 'array' | 'none';
  value_label?: string;
  value_placeholder?: string;
  supports_negate?: boolean;
  supports_case_sensitive?: boolean;
}

// =============================================================================
// Action Types
// =============================================================================

/**
 * Available action types that can be executed.
 */
export type ActionType =
  | 'create_channel'
  | 'create_group'
  | 'merge_streams'
  | 'assign_logo'
  | 'assign_tvg_id'
  | 'assign_epg'
  | 'assign_profile'
  | 'assign_channel_profile'
  | 'unassign_profile'
  | 'unassign_channel_profile'
  | 'set_channel_number'
  | 'set_radio'
  | 'set_variable'
  | 'remove_from_channel'
  | 'set_stream_priority'
  | 'probe_streams'
  | 'sort_group'
  | 'skip'
  | 'stop_processing'
  | 'log_match';

/**
 * Behavior when a channel/group already exists.
 */
export type IfExistsBehavior = 'skip' | 'merge' | 'merge_only' | 'update' | 'use_existing';

/**
 * What a Create Channel action does with the matched stream's tvg_id on a NEW
 * channel (GH #1005). 'inherit' copies it (legacy default); 'none' leaves the
 * field empty and never back-fills it on later runs.
 */
export type TvgIdMode = 'inherit' | 'none';

/**
 * An action to execute when conditions match.
 */
export interface Action {
  type: ActionType;
  name_template?: string;
  group_id?: number;
  if_exists?: IfExistsBehavior;
  tvg_id_mode?: TvgIdMode;
  /**
   * create_channel event date window (GH #1223). Absent or true: a stream whose
   * name carries an event date that is past, or further ahead than
   * event_lookahead_minutes, creates no channel. false turns the window off.
   */
  event_date_window?: boolean;
  /** create_channel look-ahead in minutes (the editor shows days). Default 129600 (90 days). */
  event_lookahead_minutes?: number;
  /**
   * create_channel event schedule (GH #1224). Absent or null: unset, and the
   * date window above applies unchanged. When set, the channel appears this
   * many minutes before the event's start time and replaces the look-ahead.
   */
  event_show_before_minutes?: number | null;
  /** create_channel assumed event length in minutes. Default 180. */
  event_duration_minutes?: number | null;
  /**
   * create_channel: minutes after the assumed end (start + length) when the
   * stream stops counting, so orphan cleanup removes its channel.
   */
  event_remove_after_minutes?: number | null;
  channel_number?: string | number;
  value?: string;
  /** set_radio (bead svpj0): true marks the channel as radio, false as not radio. Default true. */
  is_radio?: boolean;
  epg_id?: number;
  profile_id?: number;
  channel_profile_ids?: number[];
  target?: 'auto' | 'existing_channel' | 'new_channel' | 'selected' | 'all';
  find_channel_by?: 'name_exact' | 'name_regex' | 'tvg_id';
  find_channel_value?: string;
  max_streams_per_channel?: number;
  /** When true, remove streams from the target channel that no longer match this rule run. */
  remove_non_matching?: boolean;
  /**
   * merge_streams target=auto matching mode (bd-0emgo.1). When false/undefined
   * (default), the stream merges into an existing channel only on EXACT
   * normalized-name equality. When true, restores the legacy fuzzy cascade
   * (core-name / deparen / word-prefix containment / call-sign).
   */
  loose_name_match?: boolean;
  /**
   * merge_streams TARGET-channel group filter (bd-0emgo.3). After the merge
   * target is resolved, the merge is SKIPPED if the resolved channel's group
   * is in this list. This is the "keep merges OUT of group N" guard — distinct
   * from the stream-side normalized_name_not_in_group *condition* (which only
   * gates whether the rule fires). Absent/empty = no filter (back-compat).
   */
  target_channel_not_in_group?: number[];
  /**
   * merge_streams TARGET-channel group filter complement (bd-0emgo.3). When
   * non-empty, only merges when the resolved channel's group IS in this list
   * ("only merge into group N"). Absent/empty = no restriction.
   */
  target_channel_in_group?: number[];
  message?: string;
  // Name transform (for create_channel and create_group)
  name_transform_pattern?: string;
  name_transform_replacement?: string;
  // Set variable
  variable_name?: string;
  variable_mode?: 'regex_extract' | 'regex_replace' | 'literal';
  source_field?: string;
  pattern?: string;
  replacement?: string;
  template?: string;
  // EPG assignment
  set_tvg_id?: boolean;
  // Stream priority
  priority?: 'lowest' | 'highest';
  /**
   * sort_group (enhancedchannelmanager-vy4fl) — GROUP-level post-run pass,
   * NOT per-stream: alphabetically sorts and renumbers every channel in a
   * group once per run, after all streams are processed. Sort order
   * ('asc'/'desc'), starting_number, strip_numbers, and ignore_country
   * mirror the manual Sort & Renumber modal exactly (shared semantics in
   * utils/channelSort.ts; backend port in
   * backend/channel_pipeline_sort.py). ``group_id`` (reusing the field
   * above) optionally overrides the group resolved from the stream's
   * current channel/group context or the rule's target_group_id.
   */
  order?: 'asc' | 'desc';
  starting_number?: number;
  strip_numbers?: boolean;
  ignore_country?: boolean;
}

/**
 * Schema definition for an action type (for UI generation).
 */
export interface ActionSchema {
  type: ActionType;
  label: string;
  description: string;
  category: 'creation' | 'assignment' | 'management' | 'control';
  params: ActionParamSchema[];
}

export interface ActionParamSchema {
  name: string;
  label: string;
  type: 'string' | 'number' | 'select' | 'template' | 'boolean';
  required?: boolean;
  default?: string | number | boolean;
  options?: { value: string; label: string }[];
  placeholder?: string;
}

// =============================================================================
// Template Variables
// =============================================================================

/**
 * Available template variables for name templates.
 */
export type TemplateVariable =
  | '{stream_name}'
  | '{stream_group}'
  | '{tvg_id}'
  | '{tvg_name}'
  | '{quality}'
  | '{quality_raw}'
  | '{provider}'
  | '{provider_id}'
  | '{normalized_name}';

export interface TemplateVariableSchema {
  name: TemplateVariable;
  description: string;
  example: string;
}

// =============================================================================
// Rules
// =============================================================================

/**
 * A channel pipeline rule.
 */
export interface ChannelPipelineRule {
  id: number;
  name: string;
  description?: string;
  enabled: boolean;
  /** Backend-selected execution eligibility, including dates and validation. */
  runnable?: boolean;
  selection_issues?: Array<{ reason: string; errors?: string[] }>;
  priority: number;
  /** Inclusive UTC calendar-date bounds; absent/null means open-ended. */
  active_from?: string | null;
  active_until?: string | null;
  conditions: Condition[];
  actions: Action[];
  m3u_account_id?: number;
  target_group_id?: number;
  run_on_refresh: boolean;
  stop_on_first_match: boolean;
  sort_field?: string | null;
  sort_order?: 'asc' | 'desc';
  probe_on_sort?: boolean;
  sort_regex?: string | null;
  stream_sort_field?: string | null;
  stream_sort_order?: 'asc' | 'desc';
  /** When stream sort is Quality: tie-break equal resolution using M3U account priorities (same as Provider Order). */
  quality_tie_break_order?: 'asc' | 'desc';
  /** When false, equal-resolution streams keep probe/m3u-independent order (stream id tie-break only). */
  quality_m3u_tie_break_enabled?: boolean;
  normalization_group_ids?: number[];
  /** M3U account IDs that must all match within one normalized-name cohort. */
  required_provider_ids?: number[];
  skip_struck_streams?: boolean;
  orphan_action?: 'delete' | 'move_uncategorized' | 'delete_and_cleanup_groups' | 'none';
  // When true, the executor's existing-channel name lookup during
  // create_channel is scoped to the rule's target group so two rules
  // targeting different groups can create separate channels with the
  // same name instead of merging into a foreign group (GH-92).
  match_scope_target_group?: boolean;
  // Explicit rule-level scope group for merge lookups (GH #298). When
  // match_scope_target_group is on, this pins the group that name lookups
  // are restricted to across both create_channel and merge_streams. null/
  // undefined = "Auto" (create_channel falls back to the action's target
  // group; merge_streams stays group-agnostic).
  match_scope_group_id?: number | null;
  // Manual-channel isolation opt-out (PR #547). Default false = hand-built
  // (manual) channels are protected: a matching manual merge target is
  // treated as "not found" (the block is journaled + shown in the execution
  // log) and the rule may create a new auto channel instead. True = this
  // rule may merge into manual channels; each adoption is journaled.
  allow_manual_channel_merge?: boolean;
  // Fold match key (GH #645). Opt-in: when true, the create_channel
  // "if exists: merge" lookup also compares names ignoring case and ALL
  // whitespace ("Euro Sport 2" matches "EuroSport2"). Comparison key only —
  // visible channel names are never altered. Default false.
  fold_match_key?: boolean;
  /**
   * Event Sync rule kind (epic ti939). Non-null = this rule IS an event_sync
   * rule: its conditions/actions are placeholders ignored by the engine, and
   * it is excluded from pipeline execution entirely in Phase 1A
   * (preview-only — see docs/event_sync.md).
   */
  event_sync_config?: EventSyncConfig | null;
  last_run_at?: string;
  match_count: number;
  created_at: string;
  updated_at: string;
}

/**
 * Data for creating a new rule.
 */
export interface CreateRuleData {
  name: string;
  description?: string;
  enabled?: boolean;
  priority?: number;
  active_from?: string | null;
  active_until?: string | null;
  conditions: Condition[];
  actions: Action[];
  m3u_account_id?: number;
  target_group_id?: number;
  run_on_refresh?: boolean;
  stop_on_first_match?: boolean;
  sort_field?: string | null;
  sort_order?: string;
  probe_on_sort?: boolean;
  sort_regex?: string | null;
  stream_sort_field?: string | null;
  stream_sort_order?: string;
  quality_tie_break_order?: string;
  quality_m3u_tie_break_enabled?: boolean;
  normalization_group_ids?: number[];
  required_provider_ids?: number[];
  skip_struck_streams?: boolean;
  orphan_action?: string;
  match_scope_target_group?: boolean;
  // Explicit rule-level scope group for merge lookups (GH #298). null = "Auto".
  match_scope_group_id?: number | null;
  // Allow this rule to merge into hand-built manual channels (default false).
  allow_manual_channel_merge?: boolean;
  // Compare merge-lookup names ignoring spacing/case (GH #645, default false).
  fold_match_key?: boolean;
  // Event Sync rule kind (epic ti939). Validated by the backend's
  // validate_event_sync_config at save time; null explicitly clears the kind.
  event_sync_config?: EventSyncConfig | null;
}

/**
 * Data for updating an existing rule.
 */
export type UpdateRuleData = Partial<CreateRuleData>;

/**
 * Bulk update payload (fields omitted are left unchanged on the server).
 * `merge_streams_remove_non_matching` applies to all `merge_streams` actions on each rule.
 */
export type BulkUpdateRulesPatch = UpdateRuleData & {
  merge_streams_remove_non_matching?: boolean;
};

/** Response from POST /channel-pipeline/rules/bulk-update */
export interface BulkUpdateRulesResponse {
  rules: ChannelPipelineRule[];
  updated_count: number;
}

/** Response from POST /channel-pipeline/rules/reorder */
export interface ReorderRulesResponse {
  status: string;
  rule_ids: number[];
}

// =============================================================================
// Rule analyzer (bd-0gntx / bd-m1s38.2)
// =============================================================================

/** Severity of an analyzer finding. Always advisory — never gates a save. */
export type RuleAnalyzerSeverity = 'error' | 'warning' | 'info';

/**
 * A single advisory finding from the rule analyzer (e.g.
 * `REGEX_TRIVIALLY_MATCHES_ALL`, `MERGE_SCOPE_NOT_TARGET_GROUP`).
 * Shared shape across the saved-rule, from-bundle, and analyze-body endpoints.
 */
export interface RuleAnalyzerFinding {
  code: string;
  severity: RuleAnalyzerSeverity;
  field: string;
  message: string;
  suggestion: string;
  detail: Record<string, unknown>;
}

/** Per-rule findings block; `rule_id` is null for an unsaved analyze-body call. */
export interface RuleAnalyzerRuleResult {
  rule_id: number | null;
  rule_name: string;
  findings: RuleAnalyzerFinding[];
}

/** Response shape shared by every rule-analyzer endpoint. */
export interface RuleAnalyzerResponse {
  rules: RuleAnalyzerRuleResult[];
  summary: Record<RuleAnalyzerSeverity, number>;
}

/**
 * Request body for POST /channel-pipeline/rules/analyze-body — an UNSAVED rule.
 * Any subset of the create-rule fields; the backend caps conditions/actions at
 * 200 each and treats an empty body as a clean draft.
 */
export type AnalyzeRuleBodyRequest = Partial<CreateRuleData>;

// =============================================================================
// Execution
// =============================================================================

/**
 * Status of a pipeline execution.
 *
 * Terminal statuses: completed, completed_with_errors, failed, rolled_back,
 * capped, abandoned, interrupted.
 * - capped: the pipeline hit the per-run created-channel cap and stopped early.
 * - completed_with_errors: the run finished but at least one executed action
 *   failed (e.g. exclusive channel-profile membership could not be enforced —
 *   GH #720 / y3m6o.1). Distinct from green ``completed``; some channels may
 *   still have succeeded. Safe to retry by rerunning the pipeline.
 * - abandoned: the pipeline was abandoned (e.g. OOM crash); trips the
 *   run-on-refresh circuit breaker until an operator resets it.
 * - interrupted: ECM was shut down gracefully (e.g. a container update)
 *   before the run finished (GH #1206). Like abandoned it may have applied
 *   some changes, but it does NOT trip the circuit breaker.
 */
export type ExecutionStatus = 'running' | 'completed' | 'completed_with_errors' | 'failed' | 'rolled_back' | 'capped' | 'abandoned' | 'interrupted';

/**
 * How a pipeline was triggered.
 */
export type ExecutionTrigger = 'manual' | 'scheduled' | 'scheduled_selected' | 'm3u_refresh' | 'api';

/**
 * Mode of execution.
 */
export type ExecutionMode = 'execute' | 'dry_run';

export type ExecutionLogFilterCategory =
  | 'assigned'
  | 'created'
  | 'errors'
  | 'excluded'
  | 'merged'
  | 'removed'
  | 'skipped'
  | 'updated';

/**
 * A record of a pipeline execution.
 */
export interface ChannelPipelineExecution {
  id: number;
  /** Source rule identity snapshotted when a single-rule execution starts. */
  rule_id?: number | null;
  rule_name?: string | null;
  mode: ExecutionMode;
  triggered_by: ExecutionTrigger;
  scheduled_task_id?: string;
  schedule_id?: number;
  started_at: string;
  completed_at?: string;
  duration_seconds?: number;
  status: ExecutionStatus;
  streams_evaluated: number;
  streams_matched: number;
  channels_created: number;
  channels_updated: number;
  groups_created: number;
  streams_merged: number;
  streams_skipped: number;
  streams_excluded: number;
  error_message?: string;
  created_entities: CreatedEntity[];
  modified_entities: ModifiedEntity[];
  dry_run_results?: DryRunResult[];
  execution_log?: ExecutionLogEntry[];
  execution_log_total?: number;
  execution_log_filtered_total?: number;
  execution_log_filter_counts?: Partial<Record<ExecutionLogFilterCategory, number>>;
  execution_log_limit?: number;
  execution_log_offset?: number;
  rolled_back_at?: string;
  rolled_back_by?: string;
  /**
   * True while the last rollback or snapshot restore of this run left a
   * change a retry can still revert, so the run was not marked rolled back
   * (bead hjtln.19). The status stays what it was (`completed`,
   * `completed_with_errors`, `capped`, `failed`, `abandoned` or `interrupted`).
   */
  rollback_incomplete?: boolean;
  /** What that rollback left; null when `rollback_incomplete` is false. */
  rollback_not_reverted?: RollbackNotReverted | null;
  /**
   * True when a pre-run snapshot exists for this execution (ADR-010 §D6).
   * Derived by the backend from the existence of a ChannelPipelineSnapshot row;
   * gates the snapshot-restore affordance in the UI. False / absent for
   * dry-run executions, legacy runs, and runs where snapshot capture failed.
   */
  has_snapshot?: boolean;
  /**
   * Advisory, non-fatal run warnings (enhancedchannelmanager-e8p1h). Currently
   * carries rules that reference DISABLED/missing normalization groups, which
   * makes normalization silently apply nothing. Distinct from error_message —
   * the run still completes. Always present (empty array when none).
   */
  warnings?: ExecutionWarning[];
  /**
   * True only for a PURE event_sync run — event_sync rule(s) ran and NO
   * standard rules were in scope (enhancedchannelmanager-7wuhd). The
   * executions UI swaps the standard evaluated/matched/created block for the
   * event_sync summary block when this is true. A MIXED run (both kinds) is
   * false, so both blocks stack. Survives source-rule deletion (rule_id is
   * ON DELETE SET NULL). Absent/false for legacy rows and standard runs.
   */
  is_event_sync?: boolean;
  /**
   * Structured per-rule event_sync run summaries (enhancedchannelmanager-7wuhd).
   * One entry per event_sync rule that ran; empty/absent for standard runs.
   * Persisted so the executions UI can render an event_sync-aware summary
   * instead of the standard counters, which are structurally 0 for event_sync
   * runs.
   */
  event_sync_summary?: EventSyncExecutionSummary[];
  /**
   * True when this run mutated channel-profile membership non-reversibly
   * (assign_channel_profile carries no reversible previous state — y3m6o.1
   * Finding 6). Rollback and Undo will NOT restore that membership, so the
   * rollback/undo affordances disclose it (y3m6o.1 review Finding 3). Derived
   * by the backend from the persisted non_reversible_profile_changes warning.
   * Absent/false for runs that changed no profile membership.
   */
  has_non_reversible_profile_changes?: boolean;
  /** Distinguishes run-all, single-rule, and selected-rule history rows. */
  run_scope?: 'all' | 'single' | 'selected';
  /** Canonical priority/id order used for a selected-rule run. */
  selected_rule_ids?: number[];
  /** Parser result for the durable selected-rule audit payload. */
  selected_rule_integrity?: 'not_selected' | 'valid' | 'corrupt';
  /** One persisted result per selected rule, in execution order. */
  selected_rule_outcomes?: SelectedRuleOutcome[];
}

export interface SelectedRuleOutcome {
  rule_id: number;
  rule_name: string;
  rule_kind: 'standard' | 'event_sync';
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
    | 'abandoned';
  match_count?: number;
  attach_count?: number;
  error_count?: number;
  skip_reason?: string;
  cap_reason?: string;
}

/**
 * One event_sync rule's persisted run counters (enhancedchannelmanager-7wuhd).
 * Mirrors the backend attach-phase summary dict (minus the heavy
 * review_candidates payload, which is stripped before persistence). Vocabulary
 * matches the Event Sync preview panel + debug-bundle taxonomy.
 */
export interface EventSyncExecutionSummary {
  cleanup?: EventSyncCleanupSummary;
  rule_id: number | null;
  rule_name?: string | null;
  /** Secondary-provider streams evaluated against the master channels. */
  secondary_streams: number;
  /** Newly attached this run (live) / would-attach (dry-run). */
  attached: number;
  /** Already attached before this run — the idempotent no-op count. */
  already_attached: number;
  /** Matched >1 master in-band; skipped and (live) enqueued for review. */
  ambiguous_skipped: number;
  /** Matched no master above threshold. */
  unmatched: number;
  /** Secondary stream name could not be parsed into a title/start. */
  parse_failed: number;
  /** Attach attempts that errored against Dispatcharr. */
  attach_errors: number;
  /** Pairings enqueued to the review queue this run (live). */
  review_enqueued?: number;
  /** True when the per-run attach cap was reached. */
  capped?: boolean;
  /** Would-attach streams deferred because the cap tripped. */
  cap_overage?: number;
}

/**
 * A rule that references normalization groups that are disabled or missing, so
 * normalization applied no changes (enhancedchannelmanager-e8p1h).
 *
 * The backend now stamps ``type: 'disabled_normalization_group'`` on this
 * warning (y3m6o.1 review, Blocker 3) so it can be told apart from the
 * ``non_reversible_profile_changes`` warning that shares the same persisted
 * ``warnings`` JSON column. ``type`` is OPTIONAL here because rows persisted
 * before the discriminant existed carry no ``type`` — the frontend treats a
 * missing ``type`` (or one that carries ``disabled_groups``) as this variant.
 */
export interface NormalizationWarning {
  type?: 'disabled_normalization_group';
  rule_id: number;
  rule_name: string;
  disabled_groups: DisabledNormalizationGroup[];
}

/**
 * A run that changed channel-profile membership non-reversibly (y3m6o.1 review,
 * Blocker 3 / Finding 3). Rollback and Undo will NOT restore that membership.
 * Shares the persisted ``warnings`` JSON column with NormalizationWarning but
 * has a structurally distinct shape — it carries ``channel_ids`` + a ready-made
 * operator ``message`` and NO ``rule_name``/``disabled_groups``. The engine
 * appends it (backend/channel_pipeline_engine.py) on both clean ``completed``
 * runs that merely flipped membership AND ``completed_with_errors`` runs.
 */
export interface NonReversibleProfileChangesWarning {
  type: 'non_reversible_profile_changes';
  count: number;
  channel_ids: number[];
  message: string;
}

/**
 * GH #1018: a DRY RUN previewed as the M3U-refresh trigger predicts streams that
 * run would defer behind pending merges instead of creating a channel. Nothing
 * was queued. Units match the live run's deferral report: ``stream_count``
 * distinct streams, ``action_count`` deferred create actions, the existing
 * blocking ``pending_merge_ids``, and ``new_row_count`` rows a live run would
 * insert (no id until it does). ``message`` is operator-ready PREDICTED copy.
 */
export interface PendingMergeDeferralPredictedWarning {
  type: 'pending_merge_deferral_predicted';
  predicted: true;
  stream_count: number;
  action_count: number;
  pending_merge_ids: number[];
  new_row_count: number;
  message: string;
}

/**
 * Discriminated union of every warning shape the backend can persist into the
 * execution ``warnings`` column. Discriminate on ``type``; a missing ``type``
 * is a legacy NormalizationWarning row (see {@link isNormalizationWarning}).
 */
export type ExecutionWarning =
  | NormalizationWarning
  | NonReversibleProfileChangesWarning
  | PendingMergeDeferralPredictedWarning;

/**
 * True for the disabled-normalization-group warning variant. Robust to legacy
 * rows: a warning with no ``type`` is treated as this variant, and a defensive
 * ``disabled_groups`` presence check backs up the discriminant. The
 * non_reversible variant (which carries an explicit ``type`` and no
 * ``disabled_groups``) is excluded.
 */
export function isNormalizationWarning(
  w: ExecutionWarning,
): w is NormalizationWarning {
  if (
    w.type === 'non_reversible_profile_changes' ||
    w.type === 'pending_merge_deferral_predicted'
  ) {
    return false;
  }
  return (
    w.type === 'disabled_normalization_group' ||
    w.type === undefined ||
    'disabled_groups' in w
  );
}

/** True for the non-reversible profile-change warning variant. */
export function isNonReversibleProfileChangesWarning(
  w: ExecutionWarning,
): w is NonReversibleProfileChangesWarning {
  return w.type === 'non_reversible_profile_changes';
}

/** True for the GH #1018 predicted pending-merge deferral warning (dry run only). */
export function isPendingMergeDeferralPredictedWarning(
  w: ExecutionWarning,
): w is PendingMergeDeferralPredictedWarning {
  return w.type === 'pending_merge_deferral_predicted';
}

export interface DisabledNormalizationGroup {
  id: number;
  /** null when the group no longer exists (missing reference). */
  name: string | null;
  /** True when the referenced group id no longer exists. */
  missing: boolean;
}

export interface CreatedEntity {
  type: 'channel' | 'group';
  id: number;
  name: string;
}

export interface ModifiedEntity {
  type: 'channel' | 'group' | 'stream';
  id: number;
  name?: string;
  previous?: Record<string, unknown>;
}

export interface DryRunResult {
  stream_id: number;
  stream_name: string;
  rule_id: number;
  rule_name: string;
  action: string;
  would_create: boolean;
  would_modify: boolean;
  /**
   * GH #1018: present (true) only when the preview predicts the M3U-refresh
   * run would defer this create behind a pending merge instead.
   */
  would_defer?: boolean;
  /** The existing blocking row; null when a live run would insert a new one. */
  pending_merge_id?: number | null;
}

// =============================================================================
// Execution Log (per-stream detail)
// =============================================================================

export interface ExecutionLogEntry {
  stream_id: number;
  stream_name: string;
  m3u_account_id?: number;
  rules_evaluated: RuleEvaluation[];
  actions_executed: ActionLogEntry[];
}

export interface RuleEvaluation {
  rule_id: number;
  rule_name: string;
  conditions: ConditionLogEntry[];
  matched: boolean;
  was_winner: boolean;
}

export interface ConditionLogEntry {
  type: string;
  value?: string;
  matched: boolean;
  details?: string;
  connector?: 'and' | 'or';
}

export interface ActionLogEntry {
  type: string;
  description: string;
  success: boolean;
  entity_id?: number;
  error?: string;
  details?: string[];
  /**
   * GH #1018: set on a create_channel the pending-merges queue deferred (live)
   * or would defer (dry run); same shape in both modes.
   */
  pending_merge_deferred?: boolean;
  /** The existing blocking row; null for a predicted new row. */
  pending_merge_id?: number | null;
}

// =============================================================================
// Conflicts
// =============================================================================

/**
 * A conflict detected during execution.
 */
export interface ChannelPipelineConflict {
  id: number;
  execution_id: number;
  stream_id: number;
  stream_name: string;
  winning_rule_id: number;
  losing_rule_ids: number[];
  conflict_type: 'duplicate_match' | 'channel_exists' | 'group_exists';
  resolution: string;
  description: string;
  created_at: string;
}

// =============================================================================
// API Response Types
// =============================================================================

export interface RulesListResponse {
  rules: ChannelPipelineRule[];
}

export interface ExecutionsListResponse {
  executions: ChannelPipelineExecution[];
  total: number;
  page: number;
  page_size: number;
}

export interface ConflictsListResponse {
  conflicts: ChannelPipelineConflict[];
  total: number;
}

export interface ValidationResult {
  valid: boolean;
  errors: string[];
  warnings?: string[];
}

/**
 * 202-Accepted response from POST /api/channel-pipeline/run and
 * POST /api/channel-pipeline/rules/{id}/run (bd-enfsy: background-task pattern).
 *
 * Pipeline runs are now enqueued and the caller polls
 * GET /api/channel-pipeline/executions/{id} until status is terminal.
 */
export interface RunPipelineEnqueuedResponse {
  execution_id: number;
  status: 'running';
  rule_id?: number;
  rule_ids?: number[];
  message: string;
}

/**
 * Result returned by the polling-based ``runPipeline`` hook helper —
 * the terminal ChannelPipelineExecution row once polling resolves, or
 * ``undefined`` if the request errored out before completion.
 */
export type RunPipelineResponse = ChannelPipelineExecution;

export interface RollbackResponse {
  success: boolean;
  entities_removed: number;
  entities_restored: number;
  /**
   * True when a confirmed rollback of an event_sync attach run ran as the
   * surgical journal-driven unmerge (bead sfysz): only the run-added stream
   * ids were removed, post-run Dispatcharr churn preserved. Absent on the
   * legacy no-snapshot path and on snapshot full-restores.
   */
  surgical_unmerge?: boolean;
  /**
   * Channel numbers an older server's legacy (no-snapshot) rollback did not
   * put back (bead wbqlf). Since beads 96wbv and rmjpm numbers are reported
   * in the field lists below (`field: 'channel_number'`) and this is always
   * empty. Absent on the snapshot paths, which never write channel numbers.
   */
  skipped_number_restores?: SkippedNumberRestore[];
  /**
   * Channel number, logo, tvg_id, EPG and stream-profile fields a
   * no-snapshot rollback put back over a value somebody set after the run
   * (beads hjtln.30, 96wbv and rmjpm). The field was restored; this names
   * the later value it replaced.
   */
  overwritten_field_changes?: OverwrittenFieldChange[];
  /**
   * Fields a no-snapshot rollback could not restore, with the reason (beads
   * hjtln.30 and rmjpm). Channel numbers too, as `channel_number` (bead
   * 96wbv).
   */
  skipped_field_restores?: SkippedFieldRestore[];
  /**
   * For a run that merged nothing: channels whose recorded stream list the
   * rollback wrote back over a list that had changed (review M1, round 1).
   */
  stream_list_changes?: StreamListChange[];
  /**
   * Restored channel numbers another channel also uses (bead 96wbv).
   * Dispatcharr allows that, so the number was restored anyway.
   */
  number_collisions?: NumberCollision[];
  /** False when the channel list could not be read to check for collisions. */
  number_collisions_checked?: boolean;
  /**
   * Streams the journal-driven rollback did not revert: ones the run removed
   * that were not put back (bead hjtln.9), and ones it added that were not
   * taken off (`remove_failed`, bead hjtln.17). Absent on the snapshot
   * full-restore path.
   */
  streams_not_restored?: StreamNotRestored[];
  /**
   * Channels or groups the journal-driven rollback did not revert: a
   * created one it could not delete, or a modified one whose earlier state
   * it could not write back (bead hjtln.17).
   */
  entities_not_reverted?: EntityNotReverted[];
  /**
   * True when a write failed and the run was NOT marked rolled back, so the
   * rollback can be retried (bead hjtln.17). `success` is then false.
   */
  retryable?: boolean;
  error?: string;
}

/**
 * The changes an incomplete rollback left, as the execution records them
 * (bead hjtln.19): the lists its rollback or snapshot-restore response
 * returned. A list the path does not report is empty.
 */
export interface RollbackNotReverted {
  streams_not_restored: StreamNotRestored[];
  entities_not_reverted: EntityNotReverted[];
  failed_channels: FailedChannel[];
}

/** One channel or group a rollback did not revert (bead hjtln.17). */
export interface EntityNotReverted {
  entityType: 'channel' | 'group' | string;
  entityId: number;
  entityName?: string | null;
  /**
   * `delete_failed`: a channel or group the run created could not be deleted.
   * `restore_failed`: the write putting back a channel's earlier state failed.
   * `channel_deleted`: the channel no longer exists in Dispatcharr (404).
   * `rejected`: Dispatcharr refused the change with a permanent 4xx.
   * Only the first two hold the run open for a retry (DI-6 review F-2).
   */
  reason: 'delete_failed' | 'restore_failed' | 'channel_deleted' | 'rejected';
  /** The HTTP status Dispatcharr answered, for the permanent reasons. */
  statusCode?: number;
  /**
   * Why Dispatcharr refused, when ECM recognises the reason (bead 3smia).
   * `m3u_account_linked`: Dispatcharr 0.33+ will not delete a group an M3U
   * account links.
   */
  refusal?: 'm3u_account_linked';
}

/** One stream a rollback did not revert (beads hjtln.9, hjtln.17). */
export interface StreamNotRestored {
  channelId: number;
  channelName?: string | null;
  streamId: number;
  /**
   * `stream_deleted`: the stream no longer exists in Dispatcharr.
   * `stream_lookup_failed`: Dispatcharr could not be asked whether it exists.
   * `restore_failed`: the channel could not be read or written.
   * `remove_failed`: a stream the run added is still on the channel, because
   * the channel could not be read or written (bead hjtln.17).
   * `channel_deleted`: the channel no longer exists in Dispatcharr (404).
   * `rejected` / `remove_rejected`: Dispatcharr refused the write with a
   * permanent 4xx (`statusCode`); for a removed / an added stream.
   * These three do not hold the run open (DI-6 review F-2).
   */
  reason:
    | 'stream_deleted'
    | 'stream_lookup_failed'
    | 'restore_failed'
    | 'remove_failed'
    | 'channel_deleted'
    | 'rejected'
    | 'remove_rejected';
  /** The HTTP status Dispatcharr answered, for the permanent reasons. */
  statusCode?: number;
  /**
   * An Event Sync cleanup change whose outcome the run could not confirm
   * (bead hjtln.34). It blocks later Event Sync cleanup on its channel until
   * a rollback resolves it (bead dhjgy).
   */
  uncertain?: boolean;
  /** Why the rollback could not resolve that change (bead dhjgy). */
  uncertainReason?: UncertainReason;
}

/**
 * Why an Event Sync cleanup rollback could not resolve a change the run left
 * uncertain (bead dhjgy). A retry can still resolve it after the first three;
 * after the others it would stop at the same change.
 */
export type UncertainReason =
  | 'fresh_read_failed'
  | 'verification_mismatch'
  | 'write_failed'
  | 'identity_changed'
  | 'native_protected'
  | 'change_pending'
  | 'unresolvable';

/**
 * One channel field a rollback put back (or, in a preview, would put back)
 * over a value set after the run (bead hjtln.30).
 */
export interface OverwrittenFieldChange {
  channelId: number;
  channelName?: string | null;
  /**
   * `channel_number` (bead 96wbv), `logo_id`, `tvg_id`, `epg_data_id` or
   * `stream_profile_id`.
   */
  field: string;
  /** The value found on the channel; absent when it could not be read. */
  replacedValue?: unknown;
  /** The pre-run value restored. */
  restoredValue: unknown;
  /** The value the run wrote, when it was recorded. */
  runValue?: unknown;
  /**
   * `changed_since_run`: somebody changed the field after the run.
   * `no_baseline`: the run did not record what it wrote, so the replaced
   * value may be the run's own.
   * `unread`: the channel could not be read, so the restore went ahead
   * without checking the current value.
   */
  reason: 'changed_since_run' | 'no_baseline' | 'unread';
}

/** One channel field a rollback could not restore (bead hjtln.30). */
export interface SkippedFieldRestore {
  channelId: number;
  channelName?: string | null;
  field: string;
  /** The pre-run value that was not restored; absent when never recorded. */
  previousValue?: unknown;
  /**
   * `channel_deleted`: the channel no longer exists in Dispatcharr.
   * `no_previous_value`: the field's value before the run was not recorded.
   * `rejected`: Dispatcharr refused the write (`statusCode`).
   * `restore_failed`: the write failed; the rollback is left retryable.
   */
  reason: 'channel_deleted' | 'no_previous_value' | 'rejected' | 'restore_failed';
  statusCode?: number;
}

/**
 * GET /channel-pipeline/executions/{id}/rollback-preview (bead hjtln.30).
 * Read-only: what a rollback would do to channel fields.
 */
export interface RollbackPreviewResponse {
  success: boolean;
  execution_id: number;
  /** False when this rollback does not restore channel fields at all. */
  field_restores_checked: boolean;
  overwritten_field_changes: OverwrittenFieldChange[];
  skipped_field_restores: SkippedFieldRestore[];
  /** Stream lists the rollback would write back over a changed list. */
  stream_list_changes?: StreamListChange[];
  /** Restored numbers another channel would also use (bead 96wbv). */
  number_collisions?: NumberCollision[];
  /** False when the channel list could not be read to check for collisions. */
  number_collisions_checked?: boolean;
}

/** A stream as a rollback names it: the name when the channel read gave one. */
export interface RollbackStream {
  id: number;
  name?: string | null;
}

/**
 * A channel whose recorded stream list a rollback of a run that merged
 * nothing writes back (or, in a preview, would) over a list that has
 * changed (review M1, round 1).
 */
export interface StreamListChange {
  channelId: number;
  channelName?: string | null;
  /** On the channel now, not in the recorded list: the rollback takes them off. */
  removedStreams?: RollbackStream[];
  /** In the recorded list, not on the channel now: the rollback puts them back. */
  restoredStreams?: RollbackStream[];
  /** Same streams, another order: Rollback restores the order from before the run. */
  orderOnly?: boolean;
  /** The channel could not be read; the list is replaced without checking. */
  unread?: boolean;
}

/**
 * A channel number a rollback restores (or, in a preview, would restore)
 * that another channel currently uses (bead 96wbv). One entry per other
 * channel.
 */
export interface NumberCollision {
  channelId: number;
  channelName?: string | null;
  /** The restored number. */
  number: number;
  otherChannelId: number;
  otherChannelName?: string | null;
}

/** One channel number a rollback did not put back (bead wbqlf). */
export interface SkippedNumberRestore {
  channelId: number;
  channelName?: string | null;
  /** The number before the run, which was not restored. */
  previousNumber: number | null;
  /** The number the run finally left; absent for a run recorded before the check. */
  baselineNumber?: number | null;
  /** The channel's number when the rollback read it (changed_since_run only). */
  serverNumber?: number | null;
  /**
   * `not_restored_merge_rollback`: the run merged streams, so it rolled back
   * through the journal unmerge, which restores stream lists only (review S2).
   */
  // `restore_failed`: the write that would have put the number back raised;
  // the channel's earlier number records were then stopped too.
  // `channel_deleted` / `rejected`: that write got a 404 / another permanent
  // 4xx (`statusCode`), DI-6 review F-2.
  reason:
    | 'changed_since_run'
    | 'unreadable'
    | 'not_restored_merge_rollback'
    | 'restore_failed'
    | 'channel_deleted'
    | 'rejected';
  statusCode?: number;
}

/**
 * A channel that failed to restore during snapshot-restore (ADR-010 §D8 step 6).
 * Partial failures are always surfaced; a restore that fails on some channels
 * is never presented as plain success.
 */
export interface FailedChannel {
  id: number;
  name: string;
  error: string;
}

/**
 * A snapshot channel the restore skipped because Dispatcharr reports it as
 * not found (deleted since the run; bead hjtln.36): there is nothing left to
 * restore, so it is not a failure and does not hold the run open.
 */
export interface SkippedChannel {
  id: number;
  name: string;
  reason: 'channel_deleted' | string;
  statusCode?: number;
}

/**
 * A reference a snapshot restore could not write back because Dispatcharr
 * no longer has it (bead hjtln.38): a stream (removed from the list), the
 * channel group (kept as current) or the EPG entry (set to none). The rest of
 * the channel was restored.
 */
export interface DroppedReference {
  id: number;
  name: string;
  field: 'streams' | 'channel_group_id' | 'epg_data_id' | string;
  referenceId: number;
  reason: 'stream_deleted' | 'group_deleted' | 'epg_deleted' | string;
  /** What the channel got instead; absent from an older server. */
  result?: 'removed' | 'kept_current' | 'set_to_none' | string;
}

/**
 * Response from POST /channel-pipeline/executions/{id}/restore-snapshot (ADR-010 §D8).
 *
 * ``success`` is false when any channel failed (partial failures are surfaced
 * in ``failed_channels``). A 200 with ``success: false`` is a partial-failure
 * result, NOT a server error. ``skipped_channels`` lists snapshot channels
 * Dispatcharr reports as not found; it is absent from an older server and
 * from responses that are not a snapshot restore. ``dropped_references``
 * likewise lists references Dispatcharr no longer has, with what each
 * channel got instead. ``entities_not_reverted`` lists channels and groups
 * the run created whose delete Dispatcharr refused for good (``rejected``
 * with ``statusCode``; ``refusal: 'm3u_account_linked'`` for a group an M3U
 * account links): they are left in place and, since no retry can change
 * that, do not hold the run open (beads ew4p6 and 9bnrd). It is absent from
 * an older server.
 */
export interface RestoreSnapshotResponse {
  success: boolean;
  removed_channels: number;
  restored_channels: number;
  skipped_channels?: SkippedChannel[];
  dropped_references?: DroppedReference[];
  failed_channels: FailedChannel[];
  entities_not_reverted?: EntityNotReverted[];
  error?: string;
}

export interface SchemaResponse {
  conditions?: ConditionSchema[];
  actions?: ActionSchema[];
  variables?: TemplateVariableSchema[];
}

export interface YAMLExportResponse {
  yaml: string;
}

export interface YAMLImportRequest {
  yaml_content: string;
  overwrite?: boolean;
}

export interface YAMLImportedItem {
  name: string;
  action: 'created' | 'updated';
}

export interface YAMLImportError {
  rule_index: number;
  rule_name: string;
  errors: string[];
}

export interface YAMLImportResponse {
  success: boolean;
  imported: YAMLImportedItem[];
  errors: YAMLImportError[];
  warnings?: string[];
}

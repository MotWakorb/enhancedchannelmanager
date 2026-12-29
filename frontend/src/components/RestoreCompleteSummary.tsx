/**
 * Aggregate restore-result surface for a DBAS Phase-2 restore (bead 0i2vt.20).
 *
 * Renders, from a single {@link RestoreReport}:
 *
 *   1. A tri-state OUTCOME banner ({@link RestoreOutcome}). The contract is hard:
 *      a rolled-back restore is NEVER labeled "success"/"complete". `success`
 *      gets a positive banner; `partial_failed_rolled_back` reads
 *      "Restore failed — your configuration was rolled back"; and
 *      `failed_rollback_incomplete` gets the loudest treatment plus the ledger
 *      residue note so an operator can finish cleanup manually.
 *   2. A PER-ENTITY breakdown — one row per {@link EntityCategoryReport} with
 *      created / updated / skipped / failed counts; skipped and failed rows
 *      expand to their reasons (human-readable labels, not raw enum values).
 *      A dry-run category the backend could not predict renders as "not
 *      predicted" instead of four zeroes, and a category carrying a `caveat`
 *      renders it under the counts (bead tddmw).
 *
 * The SAME component renders both the dry-run counts-only preview (bead .16)
 * and the realized restore result. The `mode` prop switches the framing
 * ("Will create" vs "Created") and which counts are read (would_* vs the
 * realized counts); the per-entity machinery is identical so an operator
 * recognizes apply-vs-preview at a glance. When `mode` is omitted it is
 * inferred from `report.is_dry_run`.
 *
 * SEAM for bead .19 (logo-miss RED banner): the `bannerSlot` prop renders at the
 * very top of the summary, above the outcome banner. Bead .19 slots its
 * prominent red "N channels are missing logos" banner there (driven by
 * `report.logo_misses`) without restructuring this component.
 *
 * Styling reuses shared `.badge-*` classes from `common.css`; the
 * summary/category layout lives in `RestoreCompleteSummary.css`.
 */
import { useState } from 'react';
import type {
  EntityCategoryReport,
  LogoMissChannel,
  RestoreEntityType,
  RestoreFailureReason,
  RestoreReport,
  RestoreSkipReason,
} from '../services/api';
import { CredentialReentryNotice } from './CredentialReentryNotice';
import { ExistingChannelReattachNotice } from './ExistingChannelReattachNotice';
import { StreamReattachNotice } from './StreamReattachNotice';
import { preflightRefusalReasons } from '../utils/restorePreview';
import './RestoreCompleteSummary.css';

/** Which framing the summary renders. `dry-run` reads would_* counts. */
export type RestoreSummaryMode = 'dry-run' | 'applied';

interface RestoreCompleteSummaryProps {
  /** The aggregate restore result / dry-run plan to render. */
  report: RestoreReport;
  /**
   * Framing override. When omitted, inferred from `report.is_dry_run`
   * (`true` → 'dry-run', `false` → 'applied').
   */
  mode?: RestoreSummaryMode;
  /**
   * SEAM for bead .19 — content rendered at the very top of the summary, above
   * the outcome banner. Bead .19 injects its logo-miss RED banner here.
   */
  bannerSlot?: React.ReactNode;
}

const ENTITY_LABELS: Record<RestoreEntityType, string> = {
  m3u_account: 'M3U accounts',
  m3u_account_profile: 'M3U account profiles',
  epg_source: 'EPG sources',
  channel_group: 'Channel groups',
  channel_profile: 'Channel profiles',
  stream_profile: 'Stream profiles',
  channel: 'Channels',
  stream: 'Streams',
  user_agent: 'User agents',
  server_group: 'Server groups',
  dvr_rule: 'DVR rules',
  upcoming_recording: 'Upcoming recordings',
  settings: 'Dispatcharr settings',
  ecm_settings: 'ECM settings',
  alert_method: 'Alert methods',
  user: 'Users',
  logo: 'Logos',
};

const SKIP_REASON_LABELS: Record<RestoreSkipReason, string> = {
  existing_stream_reused: 'Reused existing stream (not updated)',
  stream_attachment_rewrite_failed: 'Exists; stream list rewrite failed',
  stream_attachment_incomplete: 'Exists; stream list not fully restorable',
  already_exists_identical: 'Already exists (identical)',
  // Deliberately NOT "identical" (bead 3t74w): a channel group is adopted on its
  // NAME with nothing else compared, and the label has to stop short of the
  // claim the restore never checked.
  already_exists_name_match: 'Already exists (matched by name)',
  excluded_by_operator: 'Excluded by operator',
  current_admin_preserved: 'Current admin preserved',
  unsupported_in_this_version: 'Unsupported in this version',
  dependency_unresolved: 'Dependency unresolved',
  // Bead 4mkoe. The two read alike and mean opposite things, so the label says
  // WHY rather than repeating "dependency": this row exists because the operator
  // excluded the category the dependency lives in, which makes it an ordinary
  // no-op beside "Excluded by operator" — not the shortfall above it.
  dependency_deselected: 'Dependency excluded by operator',
  // Bead ciabe. Says what happened rather than naming a dependency, because
  // nothing is missing: the recording's slot passed while the backup sat on
  // disk, and the destination would refuse to schedule it either. Sits beside
  // the two no-op reasons above, not beside the shortfall.
  schedule_already_past: 'Scheduled time has passed',
  // Bead v4bh6 (GH #1061). Says WHY nothing is missing: the source Dispatcharr
  // could not serve this logo's image either, so there was nothing to bring
  // back. A no-op beside the two above, never a logo miss.
  logo_source_unavailable: 'Source logo unavailable (not served by Dispatcharr)',
  // Bead nnvl1. The row was left out on purpose: its URL is one Save refuses.
  url_refused: 'URL refused (not http or https)',
  // Bead lbkez. This install's outbound address policy refuses the alert
  // method's destination; a note names the method.
  destination_refused: 'Destination refused (outbound address policy)',
  // Bead 56kbr. The profile's URL patterns were left out on purpose; a note
  // names the account and the profile.
  profile_patterns_withheld: 'URL patterns not restored (set them up again)',
  // Bead 38uza. The backup's server address for this setting was refused, so
  // the current value was kept; a note names the service and the reason.
  server_address_refused: 'Server address refused (current setting kept)',
};

const FAILURE_REASON_LABELS: Record<RestoreFailureReason, string> = {
  validation_error: 'Validation error',
  dependency_unresolved: 'Dependency unresolved',
  upstream_api_error: 'Upstream API error',
  upstream_timeout: 'Upstream timeout',
  conflict: 'Conflict',
  password_hash_unsupported: 'Password hash unsupported',
  internal_error: 'Internal error',
};

/** Count labels per mode — applied reads past tense, dry-run reads "will …". */
const COUNT_LABELS: Record<RestoreSummaryMode, { created: string; updated: string; skipped: string; failed: string }> = {
  applied: { created: 'Created', updated: 'Updated', skipped: 'Skipped', failed: 'Failed' },
  'dry-run': { created: 'Will create', updated: 'Will update', skipped: 'Will skip', failed: 'Failed' },
};

interface OutcomePresentation {
  tone: 'success' | 'warning' | 'error';
  icon: string;
  title: string;
  detail?: string;
}

/**
 * Map the outcome to its banner treatment. The rolled-back states are presented
 * as FAILURES (error tone, explicit "failed" copy) — never as success, and
 * `completed_with_failures` is presented as a WARNING: the applied state is real
 * and kept, so calling it a failure would send the operator hunting for a
 * rollback that never happened.
 */
const OUTCOME_PRESENTATION: Record<NonNullable<RestoreReport['outcome']>, OutcomePresentation> = {
  success: {
    tone: 'success',
    icon: 'check_circle',
    title: 'Restore complete',
    detail: 'Your configuration was restored.',
  },
  completed_with_failures: {
    tone: 'warning',
    icon: 'warning',
    title: 'Restore complete — some items could not be restored',
    detail:
      'Everything else was restored and nothing was rolled back. Expand the categories below to see which items failed and why.',
  },
  partial_failed_rolled_back: {
    tone: 'error',
    icon: 'cancel',
    title: 'Restore failed — your configuration was rolled back',
    detail: 'One or more items failed, so the restore was undone. Your instance is back to its pre-restore state.',
  },
  failed_rollback_incomplete: {
    tone: 'error',
    icon: 'error',
    title: 'Restore failed — state could NOT be fully rolled back',
    detail: 'A failure occurred and the automatic rollback could not remove everything it created. Your instance is in an indeterminate state. Review the residue below and finish cleanup manually.',
  },
};

function CountCell({ kind, value, label }: { kind: string; value: number; label: string }) {
  return (
    <div className="rcs-count" data-testid={`rcs-count-cell-${kind}`}>
      <span className="rcs-count-value" data-testid={`rcs-count-${kind}`}>
        {value}
      </span>
      <span className="rcs-count-label" data-testid={`rcs-label-${kind}`}>
        {label}
      </span>
    </div>
  );
}

/**
 * The LOGO row's ambiguity note (bead 5j4sd): logos the restore treated as new
 * instead of binding to a guessed existing logo. Informational, so it reads like
 * a caveat, not a failure. `null` when there is nothing to say.
 */
function logoAmbiguityNote(report: RestoreReport, mode: RestoreSummaryMode): string | null {
  const count = report.logos_ambiguous_match ?? 0;
  if (count <= 0) return null;
  return mode === 'dry-run'
    ? `${count} logo(s) would not be matched to an existing logo: several share their name or filename, so they would be treated as new.`
    : `${count} logo(s) were not matched to an existing logo: several share their name or filename, so they were treated as new.`;
}

/**
 * Every failed destination read, first one first. Older reports carry only
 * `destination_unreadable` (bead 9bspb).
 */
function destinationReadFailures(report: RestoreReport): string[] {
  if (report.destination_read_failures && report.destination_read_failures.length > 0) {
    return report.destination_read_failures;
  }
  return report.destination_unreadable ? [report.destination_unreadable] : [];
}

/**
 * The notes the summary lists. Pre-flight refusal reasons and failed
 * destination reads are their own report fields (bead 9bspb), shown in the
 * banners above, so nothing here is filtered by its wording. The read-failure
 * banner is hidden when pre-flight refused, so those reads are listed here then.
 */
function summaryNotes(report: RestoreReport): string[] {
  if (!report.preflight_refused) return report.notes;
  return [
    ...report.notes,
    ...destinationReadFailures(report).map((reason) => `The destination could not be read: ${reason}`),
  ];
}

/** How many channel names a skip row lists before summarising the rest. */
const SKIP_CHANNEL_NAME_LIMIT = 5;

/**
 * "Used by: A, B and 3 more" for a skip row that names its channels (bead
 * 260mc: a source-unavailable logo). Names only; ids are never shown here.
 */
function skipChannelsText(channels: LogoMissChannel[]): string {
  const names = channels.slice(0, SKIP_CHANNEL_NAME_LIMIT).map((c) => c.name);
  const rest = channels.length - names.length;
  return rest > 0 ? `Used by: ${names.join(', ')} and ${rest} more` : `Used by: ${names.join(', ')}`;
}

function CategoryRow({
  category,
  mode,
  note,
}: {
  category: EntityCategoryReport;
  mode: RestoreSummaryMode;
  note?: { testId: string; text: string } | null;
}) {
  const [skipOpen, setSkipOpen] = useState(false);
  const [failureOpen, setFailureOpen] = useState(false);

  const isDryRun = mode === 'dry-run';
  const created = isDryRun ? category.would_create : category.created;
  const updated = isDryRun ? category.would_update : category.updated;
  const skipped = isDryRun ? category.would_skip : category.skipped;
  const failed = category.failed;

  const labels = COUNT_LABELS[mode];
  const hasSkipDetails = category.skip_details.length > 0;
  const hasFailureDetails = category.failure_details.length > 0;
  // `predicted: false` (bead tddmw) means this preview did not predict the
  // category at all. Rendering its four zeroes would be a confident claim
  // derived from having looked at nothing — the same mistake the null
  // stream-health counters exist to stop. Say "not predicted" instead. Only a
  // preview can carry it; an apply reports facts.
  const notPredicted = isDryRun && category.predicted === false;

  return (
    <div className="rcs-category" data-testid={`rcs-category-${category.entity_type}`}>
      <div className="rcs-category-header">
        <span className="rcs-category-name">{ENTITY_LABELS[category.entity_type]}</span>
        {notPredicted ? (
          <span className="rcs-not-predicted" data-testid="rcs-not-predicted">
            Not predicted
          </span>
        ) : (
          <div className="rcs-counts">
            <CountCell kind="created" value={created} label={labels.created} />
            <CountCell kind="updated" value={updated} label={labels.updated} />
            <CountCell kind="skipped" value={skipped} label={labels.skipped} />
            <CountCell kind="failed" value={failed} label={labels.failed} />
          </div>
        )}
      </div>

      {category.caveat && (
        <p className="rcs-category-caveat" data-testid="rcs-category-caveat">
          {category.caveat}
        </p>
      )}

      {note && (
        <p className="rcs-category-caveat" data-testid={note.testId}>
          {note.text}
        </p>
      )}

      {hasSkipDetails && (
        <div className="rcs-detail-block">
          <button
            type="button"
            className="rcs-detail-toggle"
            data-testid="rcs-skip-toggle"
            aria-expanded={skipOpen}
            onClick={() => setSkipOpen((v) => !v)}
          >
            <span className="material-icons">{skipOpen ? 'expand_less' : 'expand_more'}</span>
            {labels.skipped} reasons ({category.skip_details.length})
          </button>
          {skipOpen && (
            <ul className="rcs-detail-list" data-testid="rcs-skip-details">
              {category.skip_details.map((d, i) => (
                <li key={`${d.label}-${i}`} className="rcs-detail-item">
                  <span className="badge badge-warning badge-sm">{SKIP_REASON_LABELS[d.reason]}</span>
                  <span className="rcs-detail-label">{d.label}</span>
                  {d.channels && d.channels.length > 0 && (
                    <span className="rcs-detail-message" data-testid="rcs-skip-channels">
                      {skipChannelsText(d.channels)}
                    </span>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      {hasFailureDetails && (
        <div className="rcs-detail-block">
          <button
            type="button"
            className="rcs-detail-toggle is-failure"
            data-testid="rcs-failure-toggle"
            aria-expanded={failureOpen}
            onClick={() => setFailureOpen((v) => !v)}
          >
            <span className="material-icons">{failureOpen ? 'expand_less' : 'expand_more'}</span>
            Failed reasons ({category.failure_details.length})
          </button>
          {failureOpen && (
            <ul className="rcs-detail-list" data-testid="rcs-failure-details">
              {category.failure_details.map((d, i) => (
                <li key={`${d.label}-${i}`} className="rcs-detail-item rcs-detail-item-failure">
                  <span className="badge badge-error badge-sm">{FAILURE_REASON_LABELS[d.reason]}</span>
                  <span className="rcs-detail-label">{d.label}</span>
                  {d.message && <span className="rcs-detail-message">{d.message}</span>}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

export function RestoreCompleteSummary({ report, mode, bannerSlot }: RestoreCompleteSummaryProps) {
  const effectiveMode: RestoreSummaryMode = mode ?? (report.is_dry_run ? 'dry-run' : 'applied');

  // Outcome banner only renders for a realized restore — a dry-run plan has no
  // realized outcome (report.outcome is null), so no banner.
  const presentation = report.outcome ? OUTCOME_PRESENTATION[report.outcome] : null;
  const isResidueIncomplete = report.outcome === 'failed_rollback_incomplete';
  const refusalReasons = preflightRefusalReasons(report);
  const logoNote = logoAmbiguityNote(report, effectiveMode);
  const notes = summaryNotes(report);

  return (
    <div
      className="restore-complete-summary"
      data-testid="restore-complete-summary"
      data-mode={effectiveMode}
    >
      {/* SEAM for bead .19 — logo-miss RED banner slots here, above everything. */}
      {bannerSlot}

      {/*
        Credential re-entry action item (bead 6pilh). Rendered FIRST-CLASS rather
        than through `bannerSlot`: it needs nothing but the report, so every
        caller of this component gets it — a restore whose credentials were
        redacted has perfect counts and a `success` outcome, and this is the
        only signal the operator has that nothing will actually fetch.
      */}
      <CredentialReentryNotice report={report} mode={effectiveMode} />

      {/*
        Which channels cannot play (bead d0bd3). The sibling of the credentials
        panel and first-class for the same reason: the drill's redacted restore
        reported 12 of 12 channels with NO playable stream, named every one of
        them, and the modal showed only the credentials panel — so the single
        condition that makes a restored instance useless was the one condition
        the UI omitted.
      */}
      <StreamReattachNotice report={report} mode={effectiveMode} />

      {/*
        What this restore does to channels it did NOT create (bead dfkbn). Also
        first-class rather than a slot, and rendered on the DRY RUN too: the
        count of live guide links and logos a restore would overwrite is the
        number that decides whether the operator wants that at all, and it is
        useless after the fact: the rollback ledger compensates creates, so
        nothing undoes a PATCH onto a channel the restore did not make.
      */}
      <ExistingChannelReattachNotice report={report} mode={effectiveMode} />

      {presentation && (
        <div
          className={`rcs-outcome-banner rcs-tone-${presentation.tone}`}
          data-testid="rcs-outcome-banner"
          data-outcome={report.outcome ?? undefined}
          role={presentation.tone === 'error' ? 'alert' : 'status'}
        >
          <span className="material-icons rcs-outcome-icon">{presentation.icon}</span>
          <div className="rcs-outcome-text">
            <span className="rcs-outcome-title">{presentation.title}</span>
            {presentation.detail && <span className="rcs-outcome-detail">{presentation.detail}</span>}
          </div>
        </div>
      )}

      {/*
        Pre-flight refused the plan, so nothing ran and there is no outcome to
        bannerize. Without this the empty report read as a run that found
        nothing to do (bead lfv4g).
      */}
      {report.preflight_refused && (
        <div
          className="rcs-outcome-banner rcs-tone-error"
          data-testid="rcs-preflight-refused"
          role="alert"
        >
          <span className="material-icons rcs-outcome-icon">block</span>
          <div className="rcs-outcome-text">
            <span className="rcs-outcome-title">
              {effectiveMode === 'dry-run' ? 'Preview not run' : 'Restore not run'}: pre-flight
              refused this backup
            </span>
            <span className="rcs-outcome-detail">
              Nothing was checked against your instance and nothing was changed.
            </span>
            <ul className="rcs-residue-list">
              {refusalReasons.map((reason, i) => (
                <li key={i}>{reason}</li>
              ))}
            </ul>
          </div>
        </div>
      )}

      {/*
        The destination could not be read safely, so the predicted counts
        describe the archive, not the instance, and Apply is withheld (bead
        lfv4g; see canApplyRestorePreview). Say so instead of leaving Apply
        silently missing. Wording mirrors the backend summary message.
      */}
      {!report.preflight_refused && report.destination_unreadable && (
        <div
          className="rcs-outcome-banner rcs-tone-error"
          data-testid="rcs-destination-unreadable"
          role="alert"
        >
          <span className="material-icons rcs-outcome-icon">block</span>
          <div className="rcs-outcome-text">
            <span className="rcs-outcome-title">
              {effectiveMode === 'dry-run' ? 'Preview' : 'Restore'} incomplete: the destination
              could not be read safely
            </span>
            <span className="rcs-outcome-detail">
              The predicted counts can&apos;t be trusted, so Apply is unavailable. Try again when
              the destination is reachable.
            </span>
            <ul className="rcs-residue-list">
              {destinationReadFailures(report).map((reason, i) => (
                <li key={i}>{reason}</li>
              ))}
            </ul>
          </div>
        </div>
      )}

      {isResidueIncomplete && notes.length > 0 && (
        <div className="rcs-residue-note" data-testid="rcs-residue-note" role="alert">
          <span className="rcs-residue-title">Manual cleanup required</span>
          <ul className="rcs-residue-list">
            {notes.map((note, i) => (
              <li key={i}>{note}</li>
            ))}
          </ul>
        </div>
      )}

      {/*
        Every other restore's notes (bead kuul9): the timezone, pre-#1026 and
        cleared-secret notes said what the restore did and were never shown.
      */}
      {!isResidueIncomplete && notes.length > 0 && (
        <div className="rcs-notes" data-testid="rcs-notes">
          <span className="rcs-notes-title">Notes</span>
          <ul className="rcs-residue-list">
            {notes.map((note, i) => (
              <li key={i}>{note}</li>
            ))}
          </ul>
        </div>
      )}

      <div className="rcs-categories">
        {report.preflight_refused || report.destination_unreadable ? null : report.categories.length === 0 ? (
          <div className="rcs-empty" data-testid="rcs-empty">
            No entity categories were included in this {effectiveMode === 'dry-run' ? 'preview' : 'restore'}.
          </div>
        ) : (
          report.categories.map((cat) => (
            <CategoryRow
              key={cat.entity_type}
              category={cat}
              mode={effectiveMode}
              note={
                cat.entity_type === 'logo' && logoNote
                  ? { testId: 'rcs-logo-ambiguous-note', text: logoNote }
                  : null
              }
            />
          ))
        )}
      </div>
    </div>
  );
}

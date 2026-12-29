import type {
  ChannelGroupDriftDetail,
  ReattachPopulation,
  RestoreReport,
} from '../services/api';
import type { RestoreSummaryMode } from './RestoreCompleteSummary';
import './ExistingChannelReattachNotice.css';

/**
 * Says what a restore did (or would do) to channels it did NOT create (bead dfkbn).
 *
 * The number that matters here is `existing_channels`: channels the operator
 * already had, whose live guide link or logo was replaced by the archive's. That
 * is not recoverable: the rollback ledger compensates CREATES, so nothing undoes
 * a PATCH onto a channel the restore did not make.
 *
 * It renders on the DRY RUN too, from the same report fields, which is the whole
 * point: the operator has to be able to see the destructive count BEFORE the
 * apply, not read about it afterwards. A preview that could not predict this
 * would repeat bead dgnms, where a preview mispredicted a whole category.
 *
 * Silent when there is nothing to say (an empty destination creates every
 * channel, so both populations are zero and the mode never mattered).
 *
 * CHANNEL GROUPING (bead r1ei7) is the third thing the mode governs, and it is
 * the one `preserve` still reports. A channel that already exists is never
 * overwritten, so on a populated target the lineup keeps whatever grouping the
 * destination had — drill run 12 measured seven channels in the wrong group,
 * in BOTH modes, behind a `success / failed 0` report whose counts reconciled
 * exactly. Under `preserve` the rows say what diverged and that nothing was
 * touched; under `overwrite` they say what moved.
 *
 * And when the grouping check did NOT run — the operator deselected the channel
 * groups category — the panel renders for that alone, carrying the server's
 * `channel_group_drift_note`. Otherwise a restore that examined nothing would
 * look identical to one that examined everything and found nothing, which is
 * the failure mode this whole panel exists to end.
 */

/**
 * How the relink option that keeps existing channels reads on screen.
 *
 * Quoted verbatim from ChannelReattachModeField's radio label — the remedy copy
 * below tells the operator to go and pick it, so a drifted string would point at
 * a control that does not exist.
 */
const KEEP_OPTION_LABEL = 'Keep their current guide data, logos, and grouping';

/** Upper bound on the drift rows listed by name; the count beside them is exact. */
const DRIFT_ROW_CAP = 50;

function PopulationRow({
  label,
  population,
  mode,
}: {
  label: string;
  population: ReattachPopulation;
  mode: RestoreSummaryMode;
}) {
  const preview = mode === 'dry-run';
  const changedSinceRead = population.changed_since_read_channels ?? 0;
  if (!population.existing_channels && !population.preserved_channels && !changedSinceRead) {
    return null;
  }

  return (
    <li className="ecrn-row">
      <span className="ecrn-row-label">{label}</span>
      {population.existing_channels > 0 && (
        <span className="ecrn-row-detail ecrn-destructive">
          {preview ? 'Would replace on' : 'Replaced on'}{' '}
          <strong>{population.existing_channels}</strong>{' '}
          {population.existing_channels === 1 ? 'channel' : 'channels'} you already had
          <ChannelNames
            names={population.existing_channels_named}
            total={population.existing_channels}
          />
        </span>
      )}
      {population.preserved_channels > 0 && (
        <span className="ecrn-row-detail">
          {preview ? 'Would leave' : 'Left'} <strong>{population.preserved_channels}</strong>{' '}
          existing {population.preserved_channels === 1 ? 'channel' : 'channels'} untouched
          <ChannelNames
            names={population.preserved_channels_named}
            total={population.preserved_channels}
          />
        </span>
      )}
      {/*
        Bead zyp63. Only an apply re-reads a channel before writing it, so only
        an apply can find one that changed after the restore read it.
      */}
      {changedSinceRead > 0 && (
        <span className="ecrn-row-detail" data-testid="ecrn-changed-since-read">
          Left <strong>{changedSinceRead}</strong>{' '}
          {changedSinceRead === 1 ? 'channel' : 'channels'} as found: changed on this
          install during the restore
          <ChannelNames
            names={population.changed_since_read_channels_named ?? []}
            total={changedSinceRead}
          />
        </span>
      )}
    </li>
  );
}

/**
 * The channel names behind a count, saying so when the list is short.
 *
 * The server caps each name list (REATTACH_NAMED_CHANNEL_CAP) so a
 * five-thousand-channel merge does not write ten thousand names into the task
 * record. Rendering the capped list with a full stop reads as the complete set,
 * which turns a deliberate cap into a wrong number on screen.
 */
function ChannelNames({ names, total }: { names: string[]; total: number }) {
  if (names.length === 0) return null;
  const remainder = total - names.length;
  return (
    <>
      : {names.join(', ')}
      {remainder > 0 && <>, and {remainder} more</>}
    </>
  );
}

/**
 * The channels sitting in a group the archive does not assign them (bead r1ei7).
 *
 * Names the channel AND both groups, because "7 channels are in the wrong group"
 * on its own leaves the operator to diff two group lists by hand — which is
 * exactly what the drill had to do to find this at all. Capped for the same
 * reason the name lists above are: the count is the decision input, the names
 * make it concrete, and a few dozen does that.
 */
function ChannelGroupDriftRow({
  details,
  total,
  mode,
}: {
  details: ChannelGroupDriftDetail[];
  total: number;
  mode: RestoreSummaryMode;
}) {
  const preview = mode === 'dry-run';
  const moved = details.filter((d) => d.moved).length;
  const shown = details.slice(0, DRIFT_ROW_CAP);
  const remainder = total - shown.length;

  return (
    <li className="ecrn-row" data-testid="ecrn-channel-group-drift">
      <span className="ecrn-row-label">Channel groups</span>
      <span className={`ecrn-row-detail ${moved ? 'ecrn-destructive' : ''}`}>
        {moved > 0
          ? `${preview ? 'Would move' : 'Moved'} ${moved} of ${total} `
          : `${total} `}
        {total === 1 ? 'channel' : 'channels'} you already had{' '}
        {moved > 0
          ? 'into the group this backup puts them in'
          : `${preview ? 'are' : 'were'} in a different group than this backup — left as they are`}
        <ul className="ecrn-drift-list">
          {shown.map((d, i) => (
            <li key={`${d.name}-${i}`} className="ecrn-drift-item">
              <strong>{d.name}</strong>: {d.current_group} &rarr; {d.archive_group}
            </li>
          ))}
        </ul>
        {remainder > 0 && <>and {remainder} more</>}
      </span>
    </li>
  );
}

export function ExistingChannelReattachNotice({
  report,
  mode,
}: {
  report: RestoreReport;
  mode?: RestoreSummaryMode;
}) {
  const effectiveMode: RestoreSummaryMode =
    mode ?? (report.is_dry_run ? 'dry-run' : 'applied');
  const preview = effectiveMode === 'dry-run';
  const epg = report.epg_link_reattach;
  const logo = report.logo_reattach;

  const driftDetails = report.channel_group_drift_details ?? [];
  const driftTotal = report.channel_group_drift ?? 0;
  const driftMoved = driftDetails.filter((d) => d.moved).length;
  const driftNote = report.channel_group_drift_note ?? null;

  // Moving a channel between groups is as unrecoverable as replacing its logo —
  // the rollback ledger compensates CREATES only — so it counts as touched.
  const touched =
    (epg?.existing_channels ?? 0) + (logo?.existing_channels ?? 0) + driftMoved;
  // Channels left as found because they changed after the read (bead zyp63)
  // were left alone too, just for a different reason than the mode.
  const preserved =
    (epg?.preserved_channels ?? 0) +
    (logo?.preserved_channels ?? 0) +
    (epg?.changed_since_read_channels ?? 0) +
    (logo?.changed_since_read_channels ?? 0);
  if (!touched && !preserved && !driftTotal && !driftNote) return null;

  // A restore whose ONLY finding is "one of these checks did not run" must not
  // wear the reassuring copy below. "Channels you already had were left alone"
  // is a claim about state that was inspected; the note exists precisely because
  // some of it was not.
  const noteOnly = !touched && !preserved && !driftTotal;

  return (
    <div
      className={`ecrn ${touched ? 'ecrn-warn' : ''}`}
      data-testid="existing-channel-reattach-notice"
      role={touched ? 'alert' : 'status'}
    >
      <span className="material-icons ecrn-icon" aria-hidden="true">
        {touched ? 'warning' : noteOnly ? 'info' : 'shield'}
      </span>
      <div className="ecrn-body">
        <span className="ecrn-title">
          {noteOnly
            ? 'Some channel checks did not run'
            : touched
              ? preview
                ? 'Channels you already have would be affected'
                : 'Channels you already had are affected'
              : preview
                ? 'Channels you already have would be left alone'
                : 'Channels you already had were left alone'}
        </span>
        <ul className="ecrn-list">
          {epg && <PopulationRow label="Guide data" population={epg} mode={effectiveMode} />}
          {logo && <PopulationRow label="Logos" population={logo} mode={effectiveMode} />}
          {driftTotal > 0 && (
            <ChannelGroupDriftRow
              details={driftDetails}
              total={driftTotal}
              mode={effectiveMode}
            />
          )}
          {/*
            Rendered verbatim from the server, and WITHOUT a "Channel groups"
            label: the sentence names its own subject, and a label beside it
            would read as a heading over counts that were never computed.
          */}
          {driftNote && (
            <li className="ecrn-row" data-testid="ecrn-channel-group-not-checked">
              <span className="ecrn-row-detail ecrn-row-note">{driftNote}</span>
            </li>
          )}
        </ul>
        {touched > 0 && (
          <span className="ecrn-note">
            {preview
              ? // Names the control that IS on screen. The dry-run footer has a
                // "Back to options" button for exactly this; without it, this
                // sentence pointed at a picker the results step had unmounted.
                `Undoing a restore cannot bring these back. Use “Back to options” and choose “${KEEP_OPTION_LABEL}” to leave them as they are.`
              : // Applied: there is nothing left to go back to, so say the only
                // thing that is actually true.
                `Undoing a restore cannot bring these back. To leave them as they are, run the restore again with “${KEEP_OPTION_LABEL}” selected.`}
          </span>
        )}
      </div>
    </div>
  );
}

/**
 * Bead enhancedchannelmanager-kuul9.
 *
 * 1. RestoreCompleteSummary rendered `report.notes` only when the rollback left
 *    residue, so DBAS notes (timezone, pre-#1026 shared destinations, vbbhy's
 *    "secret cleared because the backup moved its host") never reached the
 *    operator. Notes now show on every restore that has any; the residue case
 *    keeps its "Manual cleanup required" alert.
 * 2. CredentialReentryNotice told the operator to re-enter every credential "in
 *    Dispatcharr", which is wrong for an ECM-settings or alert-method row. Each
 *    row now says where its credential is entered, by its `entity_type`.
 */
import { describe, it, expect } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { RestoreCompleteSummary } from './RestoreCompleteSummary';
import type { RestoreReport } from '../services/api';

function report(overrides: Partial<RestoreReport> = {}): RestoreReport {
  return {
    contract_version: 1,
    is_dry_run: false,
    outcome: 'success',
    logo_misses: 0,
    started_at: null,
    completed_at: null,
    notes: [],
    categories: [],
    ...overrides,
  };
}

const CLEARED_NOTE =
  "This backup's Dispatcharr URL is not the current one, so the restore cleared the saved Dispatcharr API key.";

describe('RestoreCompleteSummary: notes on every restore', () => {
  it('shows the notes of a successful restore', () => {
    render(<RestoreCompleteSummary report={report({ notes: [CLEARED_NOTE, 'Second note.'] })} />);

    const notes = screen.getByTestId('rcs-notes');
    const items = within(notes).getAllByRole('listitem');
    expect(items.map((li) => li.textContent)).toEqual([CLEARED_NOTE, 'Second note.']);
    expect(screen.queryByTestId('rcs-residue-note')).not.toBeInTheDocument();
    expect(screen.queryByText('Manual cleanup required')).not.toBeInTheDocument();
  });

  it('shows the notes of a preview', () => {
    render(<RestoreCompleteSummary report={report({ is_dry_run: true, outcome: null, notes: [CLEARED_NOTE] })} />);

    expect(screen.getByTestId('rcs-notes')).toHaveTextContent(CLEARED_NOTE);
  });

  it('shows nothing when there are no notes', () => {
    render(<RestoreCompleteSummary report={report()} />);

    expect(screen.queryByTestId('rcs-notes')).not.toBeInTheDocument();
  });

  it('keeps the manual-cleanup alert for rollback residue, and lists the notes once', () => {
    render(
      <RestoreCompleteSummary
        report={report({ outcome: 'failed_rollback_incomplete', notes: ['rollback INCOMPLETE: 2 entity/entities could not be removed.'] })}
      />,
    );

    const residue = screen.getByTestId('rcs-residue-note');
    expect(residue).toHaveTextContent('Manual cleanup required');
    expect(residue).toHaveTextContent('rollback INCOMPLETE');
    expect(screen.queryByTestId('rcs-notes')).not.toBeInTheDocument();
  });

  it('lists the pre-flight refusal reasons in its banner and keeps the notes separate (bead 9bspb)', () => {
    render(
      <RestoreCompleteSummary
        report={report({
          outcome: null,
          preflight_refused: true,
          preflight_refusal_reasons: ["Duplicate channel_group name in archive: 'News'."],
          notes: [CLEARED_NOTE],
        })}
      />,
    );

    expect(screen.getByTestId('rcs-preflight-refused')).toHaveTextContent(
      "Duplicate channel_group name in archive: 'News'.",
    );
    const items = within(screen.getByTestId('rcs-notes')).getAllByRole('listitem');
    expect(items.map((li) => li.textContent)).toEqual([CLEARED_NOTE]);
  });

  it('lists every failed destination read in its banner, and none of them as notes (bead 9bspb)', () => {
    render(
      <RestoreCompleteSummary
        report={report({
          is_dry_run: true,
          outcome: null,
          destination_unreadable: 'HTTP 401 from the destination',
          destination_read_failures: ['HTTP 401 from the destination', 'HTTP 503 from the destination'],
          notes: [CLEARED_NOTE],
        })}
      />,
    );

    const banner = screen.getByTestId('rcs-destination-unreadable');
    expect(within(banner).getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      'HTTP 401 from the destination',
      'HTTP 503 from the destination',
    ]);
    const items = within(screen.getByTestId('rcs-notes')).getAllByRole('listitem');
    expect(items.map((li) => li.textContent)).toEqual([CLEARED_NOTE]);
  });

  it('falls back to the single unreadable reason when a report has no read-failure list', () => {
    render(
      <RestoreCompleteSummary
        report={report({ is_dry_run: true, outcome: null, destination_unreadable: 'HTTP 401 from the destination' })}
      />,
    );

    const banner = screen.getByTestId('rcs-destination-unreadable');
    expect(within(banner).getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      'HTTP 401 from the destination',
    ]);
  });

  it('still shows failed destination reads when pre-flight refused and the read banner is hidden', () => {
    render(
      <RestoreCompleteSummary
        report={report({
          outcome: null,
          preflight_refused: true,
          preflight_refusal_reasons: ['too many channels'],
          destination_unreadable: 'HTTP 401 from the destination',
          destination_read_failures: ['HTTP 401 from the destination'],
        })}
      />,
    );

    expect(screen.queryByTestId('rcs-destination-unreadable')).not.toBeInTheDocument();
    const items = within(screen.getByTestId('rcs-notes')).getAllByRole('listitem');
    expect(items.map((li) => li.textContent)).toEqual([
      'The destination could not be read: HTTP 401 from the destination',
    ]);
  });
});

describe('CredentialReentryNotice: where each credential is entered', () => {
  function renderRows(details: NonNullable<RestoreReport['credential_reentry_details']>) {
    render(
      <RestoreCompleteSummary
        report={report({ credentials_needing_reentry: details.length, credential_reentry_details: details })}
      />,
    );
    const notice = screen.getByTestId('credential-reentry-notice');
    return { notice, rows: within(notice).getAllByTestId('credential-reentry-row') };
  }

  it('sends an ECM settings row to ECM Settings, not Dispatcharr', () => {
    const { notice, rows } = renderRows([
      { entity_type: 'ecm_settings', label: 'ECM settings: Dispatcharr URL changed by this backup', fields: ['dispatcharr_api_key'] },
    ]);

    expect(rows[0]).toHaveTextContent('re-enter in ECM Settings');
    expect(notice.textContent).not.toContain('Dispatcharr.');
    expect(notice.textContent).not.toMatch(/in Dispatcharr/);
    expect(notice).toHaveTextContent('1 item needs credentials re-entered before it will work');
  });

  it('sends an alert method row to its Settings section', () => {
    const { rows } = renderRows([{ entity_type: 'alert_method', label: 'Ops Discord', fields: ['webhook_url'] }]);

    expect(rows[0]).toHaveTextContent('re-enter in ECM Settings, under Alert Methods');
  });

  it('keeps Dispatcharr for M3U accounts and EPG sources', () => {
    const { notice, rows } = renderRows([
      { entity_type: 'm3u_account', label: 'Infinity', fields: ['password'], destination_id: 3 },
      { entity_type: 'epg_source', label: 'SD Sports', fields: ['password'], destination_id: 7 },
    ]);

    expect(rows[0]).toHaveTextContent('re-enter in Dispatcharr');
    expect(rows[1]).toHaveTextContent('re-enter in Dispatcharr');
    // Names, not ids: the destination ids 3 and 7 are not operator text.
    expect(rows[0].textContent).toBe('Infinity — password (re-enter in Dispatcharr)');
    expect(rows[1].textContent).not.toContain('id 7');
    expect(notice).toHaveTextContent('2 accounts need credentials re-entered before they will work');
    expect(notice).toHaveTextContent('enter the credential again in Dispatcharr');
  });

  it('names each place in a mixed notice without claiming one for all', () => {
    const { notice, rows } = renderRows([
      { entity_type: 'm3u_account', label: 'Infinity', fields: ['password'], destination_id: 3 },
      { entity_type: 'ecm_settings', label: 'ECM settings', fields: ['smtp_password'] },
    ]);

    expect(rows[0]).toHaveTextContent('re-enter in Dispatcharr');
    expect(rows[1]).toHaveTextContent('re-enter in ECM Settings');
    expect(notice).toHaveTextContent('2 items need credentials re-entered before they will work');
    expect(notice.textContent).not.toContain('enter the credential again in Dispatcharr');
    expect(notice).toHaveTextContent('where its row says');
  });
});

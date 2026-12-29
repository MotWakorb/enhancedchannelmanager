/**
 * Bead enhancedchannelmanager-56kbr.
 *
 * The DBAS restore now writes M3U account profiles, in their own report
 * category. A profile whose URL patterns were left out (the backup does not
 * carry the account's login, or the account exists here with a login the
 * backup does not carry) is a skip row labelled "Account / Profile".
 */
import { describe, it, expect } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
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

describe('RestoreCompleteSummary: M3U account profiles', () => {
  it('names the category and the withheld profile by account and profile name', () => {
    render(
      <RestoreCompleteSummary
        report={report({
          categories: [
            {
              entity_type: 'm3u_account_profile',
              created: 1,
              updated: 0,
              skipped: 1,
              failed: 0,
              would_create: 0,
              would_update: 0,
              would_skip: 0,
              skip_details: [
                { reason: 'profile_patterns_withheld', label: 'Provider / Second login', source_export_id: 12 },
              ],
              failure_details: [],
            },
          ],
        })}
      />,
    );

    const row = screen.getByTestId('rcs-category-m3u_account_profile');
    expect(row).toHaveTextContent('M3U account profiles');
    fireEvent.click(within(row).getByTestId('rcs-skip-toggle'));
    const details = within(row).getByTestId('rcs-skip-details');
    expect(details).toHaveTextContent('URL patterns not restored (set them up again)');
    expect(details).toHaveTextContent('Provider / Second login');
  });
});

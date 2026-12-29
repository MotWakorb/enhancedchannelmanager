/**
 * Bead 38uza: an ECM setting the restore held back because the backup's server
 * address for it was refused is skipped with `server_address_refused`, which
 * has its own label. It used to read "Already exists (identical)", which was
 * untrue: the backup's value differed.
 */
import { describe, it, expect } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { RestoreCompleteSummary } from './RestoreCompleteSummary';
import type { RestoreReport } from '../services/api';

describe('RestoreCompleteSummary: a setting held back for a refused server address (38uza)', () => {
  it('labels the server_address_refused skip reason', () => {
    const report: RestoreReport = {
      contract_version: 1,
      is_dry_run: false,
      outcome: 'success',
      logo_misses: 0,
      started_at: null,
      completed_at: null,
      notes: [],
      categories: [
        {
          entity_type: 'ecm_settings',
          created: 0,
          updated: 1,
          skipped: 1,
          failed: 0,
          would_create: 0,
          would_update: 0,
          would_skip: 0,
          skip_details: [{ reason: 'server_address_refused', label: 'Emby base URL' }],
          failure_details: [],
        },
      ],
    };
    render(<RestoreCompleteSummary report={report} />);

    const row = screen.getByTestId('rcs-category-ecm_settings');
    fireEvent.click(within(row).getByTestId('rcs-skip-toggle'));
    const details = within(row).getByTestId('rcs-skip-details');
    expect(details).toHaveTextContent('Server address refused (current setting kept)');
    expect(details).toHaveTextContent('Emby base URL');
    expect(details).not.toHaveTextContent('identical');
  });
});

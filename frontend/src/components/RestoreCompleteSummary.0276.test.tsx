/**
 * Release 0.18.2-0276.
 *
 * 1. Bead 5z0l7: a credential re-entry row printed the raw field names
 *    (`dispatcharr_api_key`, `smtp_password`). The backend now sends
 *    `field_labels`, the names the operator's page uses, and the row shows
 *    them. A report from an older build, without labels, still shows the names.
 * 2. Bead lbkez: an alert method whose destination the outbound address policy
 *    refuses is skipped with `destination_refused`, which has its own label.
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

describe('CredentialReentryNotice: operator labels (5z0l7)', () => {
  function rows(details: NonNullable<RestoreReport['credential_reentry_details']>) {
    render(
      <RestoreCompleteSummary
        report={report({ credentials_needing_reentry: details.length, credential_reentry_details: details })}
      />,
    );
    return within(screen.getByTestId('credential-reentry-notice')).getAllByTestId('credential-reentry-row');
  }

  it('shows the labels the backend sends, not the field names', () => {
    const [settings, alert] = rows([
      {
        entity_type: 'ecm_settings',
        label: 'ECM settings',
        fields: ['dispatcharr_api_key', 'api_key', 'smtp_password'],
        field_labels: ['Dispatcharr API key', 'SMTP password'],
      },
      {
        entity_type: 'alert_method',
        label: "telegram alert method 'Phone bot'",
        fields: ['bot_token', 'chat_id'],
        field_labels: ['Bot token', 'Chat ID'],
      },
    ]);

    expect(settings.textContent).toBe(
      'ECM settings — Dispatcharr API key, SMTP password (re-enter in ECM Settings)',
    );
    expect(settings.textContent).not.toContain('dispatcharr_api_key');
    expect(alert.textContent).toBe(
      "telegram alert method 'Phone bot' — Bot token, Chat ID (re-enter in ECM Settings, under Alert Methods)",
    );
  });

  it('falls back to the field names on a report without labels', () => {
    const [row] = rows([{ entity_type: 'm3u_account', label: 'Infinity', fields: ['password'] }]);

    expect(row.textContent).toBe('Infinity — password (re-enter in Dispatcharr)');
  });
});

describe('RestoreCompleteSummary: a refused alert-method destination (lbkez)', () => {
  it('labels the destination_refused skip reason', () => {
    render(
      <RestoreCompleteSummary
        report={report({
          categories: [
            {
              entity_type: 'alert_method',
              created: 2,
              updated: 0,
              skipped: 1,
              failed: 0,
              would_create: 0,
              would_update: 0,
              would_skip: 0,
              skip_details: [{ reason: 'destination_refused', label: "ntfy alert method 'Phone'" }],
              failure_details: [],
            },
          ],
        })}
      />,
    );

    const row = screen.getByTestId('rcs-category-alert_method');
    fireEvent.click(within(row).getByTestId('rcs-skip-toggle'));
    const details = within(row).getByTestId('rcs-skip-details');
    expect(details).toHaveTextContent('Destination refused (outbound address policy)');
    expect(details).toHaveTextContent("ntfy alert method 'Phone'");
  });
});

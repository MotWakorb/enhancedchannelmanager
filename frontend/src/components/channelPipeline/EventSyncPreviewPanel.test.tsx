/**
 * Tests for the Event Sync preview panel (bead ti939.1.5 — Phase 1A).
 *
 * Pins: band rendering as text label + icon (never color alone), the
 * reconciling summary line, pre-flight failure surfacing, the distinct
 * unmatched list and parse-failure panel, and — the phase's hard
 * constraint — the ABSENCE of any apply/attach control.
 */
import { describe, it, expect, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { EventSyncPreviewPanel, EventSyncCleanupResults } from './EventSyncPreviewPanel';
import type { EventSyncPreviewResponse } from '../../types/eventSync';

it('renders uncertain history without claiming the attachment was preserved', () => {
  render(<EventSyncCleanupResults cleanup={{ error: 'mutation_outcome_uncertain', decisions: [
    { channel_id: 100, channel_name: 'Events', stream_id: 2, decision: 'uncertain', reason: 'mutation_outcome_uncertain' },
  ] }} />);
  const region = screen.getByRole('region', { name: 'Stale attachment cleanup' });
  expect(region).toHaveTextContent('1 uncertain');
  expect(region).toHaveTextContent('0 preserved');
  expect(region).toHaveTextContent('uncertain stream 2');
  expect(region).not.toHaveTextContent('Uncertain attachments preserved');
});

function buildPreview(overrides: Partial<EventSyncPreviewResponse> = {}): EventSyncPreviewResponse {
  return {
    preflight: { ok: true, failures: [] },
    summary: {
      secondary_streams: 54,
      would_attach: 42,
      ambiguous_skipped: 8,
      unmatched: 3,
      parse_failed: 1,
      master_channels: 12,
      master_channels_unparsed: 2,
      would_attach_via_review: 0,
      candidates_pending_review: 0,
    },
    streams: [
      {
        stream_id: 101,
        stream_name: 'Fubo Sports Network 07 : Yankees vs Red Sox @ 11 Jul 06:00 PM ET',
        group_id: 34,
        provider: 'Provider B',
        parsed_title: 'Yankees vs Red Sox',
        parsed_start: '2026-07-11T18:00:00-04:00',
        matched_pattern: 'slot-title-day-first-date',
        disposition: 'would_attach',
        unmatchable_reason: null,
        attach_source: 'threshold',
        would_attach_master: { channel_id: 7, name: 'Peacock 14: Yankees v Red Sox @ 11 Jul 06:00 PM ET' },
        candidates: [
          {
            master_channel_name: 'Peacock 14: Yankees v Red Sox @ 11 Jul 06:00 PM ET',
            master_channel_id: 7,
            master_parsed_title: 'Yankees v Red Sox',
            master_parsed_start: '2026-07-11T18:00:00-04:00',
            score: 0.9412,
            band: 'attach',
            team_verdict: 'agree',
            time_delta_minutes: 0,
            reject_reason: null,
            review_status: null,
          },
          {
            master_channel_name: 'Peacock 09: Mets vs Braves @ 11 Jul 06:10 PM ET',
            master_channel_id: 9,
            master_parsed_title: 'Mets vs Braves',
            master_parsed_start: '2026-07-11T18:10:00-04:00',
            score: 0.0,
            band: 'reject',
            team_verdict: 'conflict',
            time_delta_minutes: 10,
            reject_reason: 'team_token_conflict',
            review_status: null,
          },
        ],
      },
    ],
    unmatched_streams: [
      {
        stream_id: 102,
        stream_name: 'Provider B Exclusive Fight @ 11 Jul 09:00 PM ET',
        group_id: 34,
        provider: 'Provider B',
        parsed_title: 'Provider B Exclusive Fight',
        parsed_start: '2026-07-11T21:00:00-04:00',
        best_candidate: null,
      },
    ],
    parse_failures: [
      {
        group_id: 56,
        group_name: 'Provider C Events',
        reason: 'no_pattern_matched',
        count: 1,
        stream_names: ['???: mystery name'],
      },
    ],
    unparsed_master_channels: ['Peacock TBA slot'],
    truncated: false,
    ...overrides,
  };
}

describe('EventSyncPreviewPanel', () => {
  it('shows would-detach and preserve reasons without mutation controls', () => {
    render(<EventSyncPreviewPanel preview={buildPreview({ cleanup: {
      error: null, decisions: [
        { channel_id: 7, channel_name: 'Event', stream_id: 101, decision: 'would_detach', reason: 'no_longer_matches_current_rule' },
        { channel_id: 7, channel_name: 'Event', stream_id: 102, decision: 'preserve', reason: 'same_account_protected' },
      ],
    } })} loading={false} error={null} onRunPreview={vi.fn()} />);
    expect(screen.getByText(/would detach.*101/i)).toBeInTheDocument();
    expect(screen.getByText(/same account protected/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^detach/i })).not.toBeInTheDocument();
  });
  it('renders the band as a text label with an icon, never color alone', () => {
    render(
      <EventSyncPreviewPanel
        preview={buildPreview()}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
      />
    );

    const attachBadge = screen.getByLabelText('Confidence band: Attach');
    expect(attachBadge).toHaveTextContent('Attach');
    expect(within(attachBadge).getByText('check_circle')).toHaveAttribute('aria-hidden', 'true');

    const rejectBadge = screen.getByLabelText('Confidence band: Reject');
    expect(rejectBadge).toHaveTextContent('Reject');
    expect(within(rejectBadge).getByText('cancel')).toHaveAttribute('aria-hidden', 'true');

    // Team-token verdicts render as text too
    expect(screen.getByText('Team conflict (hard reject)')).toBeInTheDocument();
    expect(screen.getByText('team_token_conflict')).toBeInTheDocument();
  });

  it('renders the reconciling summary line', () => {
    render(
      <EventSyncPreviewPanel
        preview={buildPreview()}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
      />
    );

    expect(screen.getByTestId('event-sync-summary')).toHaveTextContent(
      '42 would attach, 8 ambiguous (skipped), 3 unmatched, 1 parse failure'
    );
    expect(screen.getByTestId('event-sync-summary')).toHaveTextContent(
      '12 master channels (2 unparsed)'
    );
  });

  it('shows raw provider names side by side with parsed identities', () => {
    render(
      <EventSyncPreviewPanel
        preview={buildPreview()}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
      />
    );

    const cards = screen.getByRole('list', { name: 'Match results' });
    const card = within(cards).getAllByRole('listitem')[0];
    expect(within(card).getByText('Secondary stream')).toBeInTheDocument();
    expect(within(card).getByText('Master channel (would attach)')).toBeInTheDocument();
    expect(
      within(card).getByText('Fubo Sports Network 07 : Yankees vs Red Sox @ 11 Jul 06:00 PM ET')
    ).toBeInTheDocument();
    expect(within(card).getByText('Yankees vs Red Sox')).toBeInTheDocument();
    expect(within(card).getByText('Yankees v Red Sox')).toBeInTheDocument();
  });

  it('surfaces pre-flight failures with the teaching message without hiding results', () => {
    render(
      <EventSyncPreviewPanel
        preview={buildPreview({
          preflight: {
            ok: false,
            failures: [
              {
                group_id: 12,
                role: 'master',
                check: 'master_auto_sync_on',
                expected: 'auto_channel_sync ON',
                got: 'auto_channel_sync OFF',
                message: 'Master group 12 has auto_channel_sync OFF in Dispatcharr.',
              },
            ],
          },
        })}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
      />
    );

    const preflight = screen.getByTestId('event-sync-preflight');
    expect(preflight).toHaveTextContent('Master group 12 has auto_channel_sync OFF');
    expect(preflight).toHaveTextContent('Expected auto_channel_sync ON; got auto_channel_sync OFF.');
    // Results still render alongside the failure
    expect(screen.getByTestId('event-sync-summary')).toBeInTheDocument();
  });

  it('surfaces the inert staleness-rail warning without a failure (bead 2ey2y)', () => {
    render(
      <EventSyncPreviewPanel
        preview={buildPreview({
          preflight: {
            ok: true,
            failures: [],
            warnings: [
              {
                check: 'staleness_rail_snapshots',
                expected: 'a previous-day M3U snapshot covering at least one secondary stream',
                got: 'no snapshot coverage for any of 54 secondary stream(s)',
                message: 'The stale-dateless guard is enabled but currently INERT: the guard fails open.',
              },
            ],
          },
        })}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
      />
    );

    const preflight = screen.getByTestId('event-sync-preflight');
    expect(preflight).toHaveTextContent('Pre-flight warning:');
    expect(preflight).toHaveTextContent('the guard fails open');
    expect(preflight).toHaveTextContent(
      'got no snapshot coverage for any of 54 secondary stream(s).'
    );
    // Advisory only — the results still render alongside the warning.
    expect(screen.getByTestId('event-sync-summary')).toBeInTheDocument();
  });

  it('renders no pre-flight block when checks pass and warnings are empty', () => {
    render(
      <EventSyncPreviewPanel
        preview={buildPreview()}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
      />
    );

    expect(screen.queryByTestId('event-sync-preflight')).not.toBeInTheDocument();
  });

  it('includes the staleness counts in the summary line only when non-zero (bead 2ey2y)', () => {
    const base = buildPreview();
    const { rerender } = render(
      <EventSyncPreviewPanel
        preview={{
          ...base,
          summary: {
            ...base.summary,
            stale_suspect_streams: 3,
            freshness_unknown_streams: 1,
          },
        }}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
      />
    );

    const summary = screen.getByTestId('event-sync-summary');
    expect(summary).toHaveTextContent('3 stale-suspect names');
    expect(summary).toHaveTextContent('1 name of unknown freshness');

    // Zero (or absent, on older payloads) counts add nothing.
    rerender(
      <EventSyncPreviewPanel
        preview={base}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
      />
    );
    expect(screen.getByTestId('event-sync-summary')).not.toHaveTextContent('stale-suspect');
    expect(screen.getByTestId('event-sync-summary')).not.toHaveTextContent('unknown freshness');
  });

  it('renders distinct unmatched and parse-failure panels', () => {
    render(
      <EventSyncPreviewPanel
        preview={buildPreview()}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
      />
    );

    const unmatched = screen.getByTestId('event-sync-unmatched');
    expect(unmatched).toHaveTextContent('Unmatched secondary streams (1)');
    expect(unmatched).toHaveTextContent('Provider B Exclusive Fight @ 11 Jul 09:00 PM ET');
    expect(unmatched).toHaveTextContent('None in time window');

    const failures = screen.getByTestId('event-sync-parse-failures');
    expect(failures).toHaveTextContent('Provider C Events');
    expect(failures).toHaveTextContent('1 stream (no_pattern_matched)');
    expect(failures).toHaveTextContent('???: mystery name');
  });

  it('has NO apply or attach control anywhere (Phase 1A hard constraint)', () => {
    render(
      <EventSyncPreviewPanel
        preview={buildPreview()}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
      />
    );

    expect(screen.queryByRole('button', { name: /apply|attach/i })).toBeNull();
    // The only buttons are the preview trigger itself (and paging when present)
    const buttons = screen.getAllByRole('button');
    expect(buttons.map(b => b.textContent)).toEqual([
      expect.stringMatching(/preview matches/i),
    ]);
  });

  it('runs the preview callback from the button', async () => {
    const user = userEvent.setup();
    const onRunPreview = vi.fn();
    render(
      <EventSyncPreviewPanel
        preview={null}
        loading={false}
        error={null}
        onRunPreview={onRunPreview}
      />
    );

    await user.click(screen.getByRole('button', { name: /preview matches/i }));
    expect(onRunPreview).toHaveBeenCalledTimes(1);
  });

  it('blocks the preview button with the reason when the config is incomplete', () => {
    render(
      <EventSyncPreviewPanel
        preview={null}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
        disabledReason="Pick a master group first"
      />
    );

    expect(screen.getByRole('button', { name: /preview matches/i })).toBeDisabled();
    expect(screen.getByText('Pick a master group first')).toBeInTheDocument();
  });

  it('marks review-queue state on candidates and queue-driven attaches (ti939.3.2)', () => {
    const preview = buildPreview();
    preview.summary.would_attach_via_review = 1;
    preview.summary.candidates_pending_review = 1;
    preview.streams[0].attach_source = 'review_queue';
    preview.streams[0].candidates[0].review_status = 'accepted';
    preview.streams[0].candidates[1].review_status = 'pending';

    render(
      <EventSyncPreviewPanel
        preview={preview}
        loading={false}
        error={null}
        onRunPreview={vi.fn()}
      />
    );

    // Summary line carries the queue context.
    const summary = screen.getByTestId('event-sync-summary');
    expect(summary).toHaveTextContent('1 via review-queue accept');
    expect(summary).toHaveTextContent('1 pairing pending review');

    // The would-attach card is flagged as decision-driven, not score-driven.
    expect(screen.getByText('Via review-queue accept')).toBeInTheDocument();

    // Per-candidate markers render as text + icon in the Review column.
    expect(screen.getByText('Accepted (auto-attaches)')).toBeInTheDocument();
    expect(screen.getByText('Pending review')).toBeInTheDocument();
  });

  describe('S5 provenance chips (bead sf8dj)', () => {
    it('renders a chip per matched_via entry with a caution title', () => {
      const preview = buildPreview();
      preview.streams[0].matched_via = [
        { key: 'time_window_ignored', label: 'time ignored' },
        { key: 'assume_current_date', label: 'assumed date' },
      ];
      render(
        <EventSyncPreviewPanel
          preview={preview}
          loading={false}
          error={null}
          onRunPreview={vi.fn()}
        />
      );

      const timeChip = screen.getByText('time ignored');
      expect(timeChip).toHaveClass('badge', 'badge-sm');
      expect(timeChip).toHaveAttribute('title', expect.stringMatching(/window gate is off/i));
      expect(screen.getByText('assumed date')).toHaveAttribute(
        'title',
        expect.stringMatching(/assumed to be today/i)
      );
    });

    it('renders no provenance chip on a plain default-threshold match', () => {
      render(
        <EventSyncPreviewPanel
          preview={buildPreview()}
          loading={false}
          error={null}
          onRunPreview={vi.fn()}
        />
      );

      expect(screen.queryByText('time ignored')).toBeNull();
      expect(screen.queryByText('assumed date')).toBeNull();
      expect(screen.queryByText('low threshold')).toBeNull();
      expect(screen.queryByText('master-from-stream')).toBeNull();
    });
  });
});

describe('operator exclusions (bead ti939.3.5)', () => {
  const noop = vi.fn();

  it('renders the excluded disposition, summary count, and candidate marker', () => {
    const preview = buildPreview();
    preview.summary = {
      ...preview.summary,
      would_attach: 41,
      excluded_by_operator: 1,
    };
    preview.streams = [
      {
        ...preview.streams[0],
        disposition: 'excluded_by_operator',
        attach_source: null,
        would_attach_master: null,
        excluded_masters: [
          'Peacock 14: Yankees v Red Sox @ 11 Jul 06:00 PM ET',
        ],
        candidates: [
          {
            ...preview.streams[0].candidates[0],
            excluded: true,
          },
        ],
      },
    ];
    render(
      <EventSyncPreviewPanel
        preview={preview}
        loading={false}
        error={null}
        onRunPreview={noop}
      />,
    );

    // Summary line carries the fifth count.
    expect(screen.getByTestId('event-sync-summary')).toHaveTextContent(
      '1 excluded by operator',
    );
    // The card badge is the distinct disposition (text + icon).
    expect(screen.getByText('Excluded by operator')).toBeInTheDocument();
    // The row says WHICH master is excluded...
    expect(
      screen.getByText(/Never attaches to: Peacock 14: Yankees v Red Sox/),
    ).toBeInTheDocument();
    // ...and the candidate entry carries the never-attach marker.
    expect(screen.getByText('Excluded (never attaches)')).toBeInTheDocument();
  });

  it('omits exclusion chrome when nothing is excluded', () => {
    render(
      <EventSyncPreviewPanel
        preview={buildPreview()}
        loading={false}
        error={null}
        onRunPreview={noop}
      />,
    );
    expect(screen.getByTestId('event-sync-summary')).not.toHaveTextContent(
      'excluded by operator',
    );
    expect(screen.queryByText(/Never attaches to:/)).not.toBeInTheDocument();
  });
});

// enhancedchannelmanager-2vv9i: the Review step renders this table in a ~355px
// rail, so it scrolls horizontally inside its wrap. A scroll container is only
// usable without a mouse if it can take focus, and only understandable by a
// screen reader if it is named. This pins that the Best candidate column (the
// one that explains WHY a stream did not match) is present and reachable.
// Layer: component wiring (jsdom has no layout). The geometry was checked
// separately, once, in a real browser: a Playwright static-HTML harness that
// loads this panel's real CSS (EventSyncPreviewPanel.css) around the same table
// markup, at a 1000px modal with a 355px right rail. There the Best candidate
// cell widens from 152px to 285px and scrolls fully into view. That harness is
// not part of the test suite and does not exercise the React component.
describe('unmatched table is a reachable scroll region (bead 2vv9i)', () => {
  const withCandidate = () => buildPreview({
    unmatched_streams: [{
      stream_id: 102,
      stream_name: 'Provider B Exclusive Fight @ 11 Jul 09:00 PM ET',
      group_id: 34,
      provider: 'Provider B',
      parsed_title: 'Provider B Exclusive Fight',
      parsed_start: '2026-07-11T21:00:00-04:00',
      best_candidate: {
        master_channel_name: 'Peacock 14: Some Other Fight @ 12 Jul 09:00 PM ET',
        master_channel_id: 9,
        master_parsed_title: 'Some Other Fight',
        master_parsed_start: '2026-07-12T21:00:00-04:00',
        score: 0.41,
        band: 'reject',
        reject_reason: 'time_delta_exceeded',
      } as never,
    }],
  });

  it('exposes the Best candidate column header and its cell text', () => {
    render(<EventSyncPreviewPanel preview={withCandidate()} loading={false} error={null} onRunPreview={vi.fn()} />);
    const table = within(screen.getByTestId('event-sync-unmatched')).getByRole('table');
    const headers = within(table).getAllByRole('columnheader').map(h => h.textContent);
    expect(headers).toContain('Best candidate');
    const cell = within(table).getByText(/Peacock 14: Some Other Fight/);
    expect(cell).toHaveTextContent(/score 0\.41/);
    expect(cell).toHaveTextContent(/time_delta_exceeded/);
  });

  it('wraps the table in a named, keyboard-focusable region', async () => {
    const user = userEvent.setup();
    render(<EventSyncPreviewPanel preview={withCandidate()} loading={false} error={null} onRunPreview={vi.fn()} />);
    const region = within(screen.getByTestId('event-sync-unmatched')).getByRole('region', {
      name: /unmatched secondary streams/i,
    });
    expect(region).toHaveAttribute('tabindex', '0');
    expect(region).toContainElement(within(region).getByRole('table'));
    // Reachable by Tab from the section's preceding content.
    region.ownerDocument.body.focus();
    let reached = false;
    for (let i = 0; i < 40 && !reached; i += 1) {
      await user.tab();
      reached = region.ownerDocument.activeElement === region;
    }
    expect(reached).toBe(true);
  });

  it('names the promotion table region too', () => {
    render(<EventSyncPreviewPanel preview={buildPreview({
      promotion: {
        enabled: true, target_group_id: 40, would_promote: 1, would_promote_streams: 1,
        would_create: 1, would_attach_existing: 0, capped: false, cap: 50, cap_overage: 0,
        units: [{
          channel_name: 'Fight', action: 'create', event_key: 'k', dateless: false,
          existing_channel_id: null,
          streams: [{ stream_id: 1, stream_name: 's', provider: 'P', group_id: 1, disposition: 'unmatched' }],
        }],
      } as never,
    })} loading={false} error={null} onRunPreview={vi.fn()} />);
    const region = within(screen.getByTestId('event-sync-would-promote')).getByRole('region', {
      name: /would promote/i,
    });
    expect(region).toHaveAttribute('tabindex', '0');
  });
});

describe('unmatched-event promotion (bead ti939.4.1)', () => {
  const noop = vi.fn();

  function promotedPreview(): EventSyncPreviewResponse {
    return buildPreview({
      summary: {
        ...buildPreview().summary,
        would_promote: 1,
        would_promote_streams: 2,
      },
      unmatched_streams: [
        {
          stream_id: 102,
          stream_name: 'Provider B Exclusive Fight @ 11 Jul 09:00 PM ET',
          group_id: 34,
          provider: 'Provider B',
          parsed_title: 'Provider B Exclusive Fight',
          parsed_start: '2026-07-11T21:00:00-04:00',
          best_candidate: null,
          would_promote: true,
          promote_action: 'create',
          promote_channel_name: 'Provider B Exclusive Fight @ Jul 11 09:00 PM',
        },
        {
          stream_id: 103,
          stream_name: '??? partial identity',
          group_id: 34,
          provider: 'Provider B',
          parsed_title: 'Partial',
          parsed_start: null,
          best_candidate: null,
          would_promote: false,
        },
      ],
      promotion: {
        enabled: true,
        target_group_id: 40,
        would_promote: 1,
        would_promote_streams: 2,
        would_create: 1,
        would_attach_existing: 0,
        cap: 25,
        capped: false,
        cap_overage: 0,
        units: [
          {
            channel_name: 'Provider B Exclusive Fight @ Jul 11 09:00 PM',
            action: 'create',
            event_key: 'provider b exclusive fight|2026-07-12T01:00:00+00:00',
            dateless: false,
            existing_channel_id: null,
            streams: [
              {
                stream_id: 102,
                stream_name: 'Provider B Exclusive Fight @ 11 Jul 09:00 PM ET',
                provider: 'Provider B',
                group_id: 34,
                disposition: 'unmatched',
              },
              {
                stream_id: 555,
                stream_name: 'Alt Provider Exclusive Fight @ 11 Jul 09:00 PM ET',
                provider: 'Provider D',
                group_id: 35,
                disposition: 'unmatched',
              },
            ],
          },
        ],
      },
    });
  }

  it('renders the Would promote section between unmatched and parse failures', () => {
    render(
      <EventSyncPreviewPanel
        preview={promotedPreview()}
        loading={false}
        error={null}
        onRunPreview={noop}
      />
    );
    const section = screen.getByTestId('event-sync-would-promote');
    expect(within(section).getByText('Would promote (1)')).toBeInTheDocument();
    expect(
      within(section).getByText('Provider B Exclusive Fight @ Jul 11 09:00 PM')
    ).toBeInTheDocument();
    expect(within(section).getByText('Create new channel')).toBeInTheDocument();
    // Both clustered streams are listed under the one unit.
    expect(
      within(section).getByText(/Alt Provider Exclusive Fight/)
    ).toBeInTheDocument();
    // The honest ownership copy — creation AND deletion.
    expect(
      within(section).getByText(/deletes a promoted channel/i)
    ).toBeInTheDocument();
    // Section order: unmatched → would-promote → parse failures.
    const results = document.querySelector('.event-sync-preview-results')!;
    const testids = [...results.querySelectorAll('[data-testid]')].map(
      el => el.getAttribute('data-testid')
    );
    expect(testids.indexOf('event-sync-unmatched')).toBeLessThan(
      testids.indexOf('event-sync-would-promote')
    );
    expect(testids.indexOf('event-sync-would-promote')).toBeLessThan(
      testids.indexOf('event-sync-parse-failures')
    );
  });

  it('annotates unmatched rows with the promotion verdict and counts the summary', () => {
    render(
      <EventSyncPreviewPanel
        preview={promotedPreview()}
        loading={false}
        error={null}
        onRunPreview={noop}
      />
    );
    expect(screen.getByTestId('event-sync-summary').textContent).toContain(
      '1 would promote'
    );
    const unmatched = screen.getByTestId('event-sync-unmatched');
    expect(within(unmatched).getByText('Would promote')).toBeInTheDocument();
    expect(
      within(unmatched).getByText(
        /Yes — new channel 'Provider B Exclusive Fight @ Jul 11 09:00 PM'/
      )
    ).toBeInTheDocument();
    expect(
      within(unmatched).getByText('No — incomplete parsed identity')
    ).toBeInTheDocument();
  });

  it('renders no promotion chrome when the payload has no promotion block', () => {
    render(
      <EventSyncPreviewPanel
        preview={buildPreview()}
        loading={false}
        error={null}
        onRunPreview={noop}
      />
    );
    expect(screen.queryByTestId('event-sync-would-promote')).toBeNull();
    expect(screen.getByTestId('event-sync-summary').textContent).not.toContain(
      'would promote'
    );
    const unmatched = screen.getByTestId('event-sync-unmatched');
    expect(within(unmatched).queryByText('Would promote')).toBeNull();
  });

  it('surfaces the promotion cap warning', () => {
    const preview = promotedPreview();
    preview.promotion!.capped = true;
    preview.promotion!.cap_overage = 3;
    render(
      <EventSyncPreviewPanel
        preview={preview}
        loading={false}
        error={null}
        onRunPreview={noop}
      />
    );
    const section = screen.getByTestId('event-sync-would-promote');
    expect(
      within(section).getByText(/Promotion cap reached \(25\): 3 events deferred/)
    ).toBeInTheDocument();
  });
});

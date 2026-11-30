/**
 * A match the backend flags `requires_review` (bead enhancedchannelmanager-
 * h2noa review): its best candidate was seeded only by a call sign read from
 * the channel's streams. It must land in "need review" whatever its score
 * and whatever the configured auto-match threshold, because the threshold
 * is a setting and a score cannot say "unconfirmed source".
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { BulkEPGAssignModal } from './BulkEPGAssignModal';
import type { Channel, EPGSource } from '../types';
import type { EPGMatchResponse, EPGMatchChannelResult } from '../services/api';

vi.mock('../services/api', () => ({
  matchChannelsToEPG: vi.fn(),
}));

import * as api from '../services/api';

const SOURCE = {
  id: 1, name: 'XMLTV', source_type: 'xmltv', is_active: true, priority: 0,
} as unknown as EPGSource;

const CHANNELS = [
  { id: 100, name: 'ABC New York' },
  { id: 5, name: 'ESPN' },
] as unknown as Channel[];

function result(id: number, name: string, score: number, requiresReview: boolean): EPGMatchChannelResult {
  return {
    channel_id: id,
    channel_name: name,
    detected_country: null,
    status: requiresReview ? 'multiple' : 'exact',
    best_score: score,
    requires_review: requiresReview,
    matches: [{
      epg_id: id, epg_name: `${name} guide`, tvg_id: `${id}.us`, epg_source: 1,
      confidence: score, match_type: requiresReview ? 'callsign' : 'exact',
      match_source: requiresReview ? 'stream_call_sign' : 'name',
    }],
  };
}

async function runMatch(threshold: number) {
  const response: EPGMatchResponse = {
    exact: [result(5, 'ESPN', 92, false)],
    multiple: [result(100, 'ABC New York', 95, true)],
    none: [],
    summary: { total_channels: 2, exact_count: 1, multiple_count: 1, none_count: 0, match_time_ms: 1 },
  };
  vi.mocked(api.matchChannelsToEPG).mockResolvedValue(response);
  render(
    <BulkEPGAssignModal
      isOpen
      selectedChannels={CHANNELS}
      epgData={[]}
      epgSources={[SOURCE]}
      onClose={vi.fn()}
      onAssign={vi.fn()}
      epgAutoMatchThreshold={threshold}
    />,
  );
  fireEvent.click(screen.getByRole('button', { name: /Match 2 Channels/ }));
  await screen.findByText(/need review/);
}

describe('BulkEPGAssignModal requires_review', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('keeps a flagged match in need review even above the threshold', async () => {
    await runMatch(80);

    expect(screen.getByText(/1 matched/)).toBeInTheDocument();
    expect(screen.getByText(/1 need review/)).toBeInTheDocument();
  });

  it('keeps it in need review with the threshold lowered to zero', async () => {
    await runMatch(0);

    expect(screen.getByText(/1 matched/)).toBeInTheDocument();
    expect(screen.getByText(/1 need review/)).toBeInTheDocument();
  });
});

/**
 * Confirmation review of h2noa (probe review-uxb1/fe/assign.probe.tsx): the
 * flagged lead was pre-selected like any conflict, so the primary
 * "Assign 1 Channel" staged it without the operator ever opening review.
 * A flagged channel is assigned only after an explicit pick.
 */
describe('BulkEPGAssignModal stream call-sign leads are never picked for the operator', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  async function openReview(results: EPGMatchChannelResult[], channels: Channel[]) {
    const onAssign = vi.fn();
    vi.mocked(api.matchChannelsToEPG).mockResolvedValue({
      exact: results.filter(r => r.status === 'exact'),
      multiple: results.filter(r => r.status === 'multiple'),
      none: [],
      summary: { total_channels: results.length, exact_count: 0, multiple_count: 0, none_count: 0, match_time_ms: 1 },
    });
    render(
      <BulkEPGAssignModal
        isOpen
        selectedChannels={channels}
        epgData={[]}
        epgSources={[SOURCE]}
        onClose={vi.fn()}
        onAssign={onAssign}
        epgAutoMatchThreshold={80}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Match \d+ Channels?/ }));
    await screen.findByText(/need review/);
    return onAssign;
  }

  const NBC = { id: 101, name: 'NBC Chicago' } as unknown as Channel;

  it('does not stage the lead from the primary Assign button', async () => {
    const onAssign = await openReview([result(100, 'ABC New York', 77, true)], [CHANNELS[0]]);

    const assign = screen.getByRole('button', { name: /Assign \d+ Channels?/ });
    expect(assign).toHaveTextContent('Assign 0 Channels');
    expect(assign).toBeDisabled();
    fireEvent.click(assign);
    expect(onAssign).not.toHaveBeenCalled();
  });

  it('leaves the lead unpicked when best guesses are accepted', async () => {
    const onAssign = await openReview(
      [result(100, 'ABC New York', 77, true), { ...result(101, 'NBC Chicago', 60, false), status: 'multiple' }],
      [CHANNELS[0], NBC],
    );

    fireEvent.click(screen.getByRole('button', { name: /Accept Best Guesses/ }));
    const assign = screen.getByRole('button', { name: /Assign \d+ Channels?/ });
    expect(assign).toHaveTextContent('Assign 1 Channel');
    fireEvent.click(assign);

    expect(onAssign).toHaveBeenCalledTimes(1);
    expect(onAssign.mock.calls[0][0].map((a: { channelId: number }) => a.channelId)).toEqual([101]);
  });

  it('badges the lead and assigns it once the operator picks it', async () => {
    const onAssign = await openReview([result(100, 'ABC New York', 77, true)], [CHANNELS[0]]);

    fireEvent.click(screen.getByRole('button', { name: /Review Changes/ }));
    expect(screen.getByText('From stream call sign')).toBeVisible();
    const radio = screen.getByRole('radio', { name: /ABC New York guide/ });
    expect(radio).not.toBeChecked();

    fireEvent.click(radio);
    const assign = screen.getByRole('button', { name: /Assign \d+ Channels?/ });
    expect(assign).toHaveTextContent('Assign 1 Channel');
    fireEvent.click(assign);
    expect(onAssign.mock.calls[0][0].map((a: { channelId: number }) => a.channelId)).toEqual([100]);
  });
});

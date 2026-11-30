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

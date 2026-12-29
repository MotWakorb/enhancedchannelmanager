/**
 * Shared-EPG-link warning in the bulk EPG assign review step (beads
 * enhancedchannelmanager-k9e4y + enhancedchannelmanager-0r0w7).
 *
 * POST /api/epg/match already returns `shared_epg_links`: every group of two
 * or more selected channels linked to the SAME epg_data_id (the
 * West-shows-East fingerprint). Before this work the modal read only
 * exact / multiple / none / summary, so the warning never reached the
 * operator. These tests drive the real modal through configure -> match ->
 * review with a mocked match response and assert what the operator sees.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';
import { BulkEPGAssignModal } from './BulkEPGAssignModal';
import type { Channel, EPGSource } from '../types';
import type { EPGMatchResponse } from '../services/api';

vi.mock('../services/api', () => ({
  matchChannelsToEPG: vi.fn(),
}));

import * as api from '../services/api';

function makeChannel(id: number, name: string, epgDataId: number | null): Channel {
  return { id, name, epg_data_id: epgDataId } as unknown as Channel;
}

const SOURCE: EPGSource = {
  id: 1,
  name: 'XMLTV',
  source_type: 'xmltv',
  url: null,
  api_key: null,
  username: null,
  is_active: true,
  file_path: null,
  refresh_interval: 0,
  priority: 0,
  status: 'success' as EPGSource['status'],
  last_message: null,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: null,
  custom_properties: null,
  epg_data_count: '0',
};

const CHANNELS = [
  makeChannel(10, 'USA Network', 500),
  makeChannel(55, 'USA Network West', 500),
  makeChannel(70, 'CNN', null),
];

function baseResponse(): EPGMatchResponse {
  return {
    exact: [],
    multiple: [],
    none: CHANNELS.map((ch) => ({
      channel_id: ch.id,
      channel_name: ch.name,
      detected_country: null,
      status: 'none' as const,
      best_score: 0,
      matches: [],
    })),
    summary: {
      total_channels: 3,
      exact_count: 0,
      multiple_count: 0,
      none_count: 3,
      match_time_ms: 1,
      shared_link_groups: 0,
    },
    shared_epg_links: {
      shared_links: [],
      summary: { shared_link_groups: 0, affected_channels: 0, total_channels: 3 },
    },
  };
}

async function runMatch(response: EPGMatchResponse) {
  vi.mocked(api.matchChannelsToEPG).mockResolvedValue(response);
  render(
    <BulkEPGAssignModal
      isOpen
      selectedChannels={CHANNELS}
      epgData={[]}
      epgSources={[SOURCE]}
      onClose={vi.fn()}
      onAssign={vi.fn()}
    />,
  );
  fireEvent.click(screen.getByRole('button', { name: /Match 3 Channels/ }));
  // The review step's summary row is the settled observable for the match.
  await screen.findByText(/3 unmatched/);
}

describe('BulkEPGAssignModal shared EPG link warning', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('names each shared EPG entry and every channel linked to it', async () => {
    const response = baseResponse();
    response.summary.shared_link_groups = 1;
    response.shared_epg_links = {
      shared_links: [
        {
          epg_data_id: 500,
          epg_name: 'USA Network East',
          tvg_id: 'USANetwork.us',
          epg_source_id: 1,
          count: 2,
          channels: [
            { channel_id: 10, channel_name: 'USA Network' },
            { channel_id: 55, channel_name: 'USA Network West' },
          ],
        },
      ],
      summary: { shared_link_groups: 1, affected_channels: 2, total_channels: 3 },
    };

    await runMatch(response);

    const warning = screen.getByRole('region', { name: /channels share one EPG entry/i });
    expect(warning).toHaveTextContent('2 channels share one EPG entry');
    const items = within(warning).getAllByRole('listitem');
    expect(items).toHaveLength(1);
    expect(items[0]).toHaveTextContent('USA Network East');
    expect(items[0]).toHaveTextContent('USANetwork.us');
    expect(items[0]).toHaveTextContent('USA Network, USA Network West');
  });

  it('reports the affected-channel and group counts across several groups', async () => {
    const response = baseResponse();
    response.shared_epg_links = {
      shared_links: [
        {
          epg_data_id: 500,
          epg_name: 'USA Network East',
          tvg_id: 'USANetwork.us',
          epg_source_id: 1,
          count: 2,
          channels: [
            { channel_id: 10, channel_name: 'USA Network' },
            { channel_id: 55, channel_name: 'USA Network West' },
          ],
        },
        {
          // Enrichment row absent (e.g. the shared row lives in a source the
          // operator did not select): fall back to the id.
          epg_data_id: 777,
          epg_name: null,
          tvg_id: null,
          epg_source_id: null,
          count: 3,
          channels: [
            { channel_id: 1, channel_name: 'AMC' },
            { channel_id: 2, channel_name: 'AMC West' },
            { channel_id: 3, channel_name: 'AMC HD' },
          ],
        },
      ],
      summary: { shared_link_groups: 2, affected_channels: 5, total_channels: 3 },
    };

    await runMatch(response);

    const warning = screen.getByRole('region', { name: /channels share/i });
    expect(warning).toHaveTextContent('5 channels share 2 EPG entries');
    const items = within(warning).getAllByRole('listitem');
    expect(items).toHaveLength(2);
    expect(items[1]).toHaveTextContent('EPG entry #777');
    expect(items[1]).toHaveTextContent('AMC, AMC West, AMC HD');
  });

  it('caps the list at ten entries and counts the rest', async () => {
    const response = baseResponse();
    const groups = Array.from({ length: 13 }, (_, i) => ({
      epg_data_id: 1000 + i,
      epg_name: `Entry ${i + 1}`,
      tvg_id: null,
      epg_source_id: 1,
      count: 2,
      channels: [
        { channel_id: 2 * i + 1, channel_name: `A${i + 1}` },
        { channel_id: 2 * i + 2, channel_name: `B${i + 1}` },
      ],
    }));
    response.shared_epg_links = {
      shared_links: groups,
      summary: { shared_link_groups: 13, affected_channels: 26, total_channels: 26 },
    };

    await runMatch(response);

    const warning = screen.getByRole('region', { name: /channels share/i });
    expect(warning).toHaveTextContent('26 channels share 13 EPG entries');
    const items = within(warning).getAllByRole('listitem');
    expect(items).toHaveLength(11);
    expect(items[9]).toHaveTextContent('Entry 10');
    expect(items[10]).toHaveTextContent('and 3 more shared entries');
  });

  it('says the warning clears only after the fix is applied and the channels are matched again', async () => {
    const response = baseResponse();
    response.shared_epg_links = {
      shared_links: [{
        epg_data_id: 500, epg_name: 'USA Network East', tvg_id: 'USANetwork.us', epg_source_id: 1, count: 2,
        channels: [{ channel_id: 10, channel_name: 'USA Network' }, { channel_id: 55, channel_name: 'USA Network West' }],
      }],
      summary: { shared_link_groups: 1, affected_channels: 2, total_channels: 3 },
    };

    await runMatch(response);

    const warning = screen.getByRole('region', { name: /channels share/i });
    expect(warning).toHaveTextContent(/Assign stages the change in Edit Mode/);
    expect(warning).toHaveTextContent(/Done → Apply All/);
    expect(warning).toHaveTextContent(/select these channels and match again/);
  });

  it('shows no warning when no selected channels share an EPG entry', async () => {
    await runMatch(baseResponse());

    expect(screen.queryByRole('region', { name: /share/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/share one EPG entry/i)).not.toBeInTheDocument();
  });

  it('tolerates a match response without the shared_epg_links field', async () => {
    const response = baseResponse();
    delete (response as Partial<EPGMatchResponse>).shared_epg_links;

    await runMatch(response);

    expect(screen.queryByRole('region', { name: /share/i })).not.toBeInTheDocument();
  });
});

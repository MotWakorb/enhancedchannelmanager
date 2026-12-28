/**
 * An Event Sync cleanup rollback that reached a change the run left
 * uncertain says so, and offers a retry only when a retry can resolve it
 * (bead enhancedchannelmanager-i98yv).
 *
 * The backend resolves such a change with the rollback's verified inverse
 * (bead dhjgy). When it cannot confirm it, the execution lists the change
 * with `uncertain: true` and an `uncertainReason`. After `fresh_read_failed`,
 * `verification_mismatch` or `write_failed` a retry can still resolve it; after
 * the other reasons a retry would stop at the same change, and the route
 * answers 400 with a `detail` naming it.
 */
import type * as React from 'react';
import { describe, it, expect, beforeAll, afterAll, afterEach } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import {
  server,
  mockDataStore,
  resetMockDataStore,
  createMockChannelPipelineExecution,
} from '../../test/mocks/server';
import { ChannelPipelineTab } from './ChannelPipelineTab';
import { NotificationProvider } from '../../contexts/NotificationContext';
import { AuthProvider } from '../../hooks/useAuth';
import type { RollbackNotReverted, StreamNotRestored } from '../../types/channelPipeline';

const renderWithProviders = (ui: React.JSX.Element) =>
  render(
    <AuthProvider>
      <NotificationProvider>{ui}</NotificationProvider>
    </AuthProvider>
  );

beforeAll(() => server.listen({ onUnhandledRequest: 'error' }));
afterEach(() => {
  server.resetHandlers();
  resetMockDataStore();
});
afterAll(() => server.close());

/** The run attached stream 40 to Sports HD and could not confirm it; it also
 * detached stream 41, which was confirmed. */
const left = (uncertain: Partial<StreamNotRestored>): RollbackNotReverted => ({
  streams_not_restored: [
    {
      channelId: 3, channelName: 'Sports HD', streamId: 40, reason: 'remove_failed',
      uncertain: true, ...uncertain,
    },
    { channelId: 3, channelName: 'Sports HD', streamId: 41, reason: 'restore_failed' },
  ],
  entities_not_reverted: [],
  failed_channels: [],
});

const flaggedRun = (id: number, record: RollbackNotReverted) =>
  createMockChannelPipelineExecution({
    id, status: 'completed', mode: 'execute', has_snapshot: false, is_event_sync: true,
    rollback_incomplete: true, rollback_not_reverted: record,
  });

const openDetails = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.click(await screen.findByRole('button', { name: /view details/i }));
  const details = await screen.findByRole('dialog', { name: 'Execution Details' });
  return within(details).findByRole('region', { name: 'Rollback incomplete' });
};

describe('ChannelPipelineTab: a change the run left uncertain (i98yv)', () => {
  it('names the change and why a retry would stop there, and offers no retry', async () => {
    const user = userEvent.setup();
    mockDataStore.channelPipelineExecutions.push(
      flaggedRun(601, left({ uncertainReason: 'identity_changed' })),
    );

    renderWithProviders(<ChannelPipelineTab />);

    const marker = await screen.findByTestId('rollback-incomplete-marker');
    expect(marker.title).toMatch(/the run could not confirm whether it added stream 40 to sports hd/i);
    expect(marker.title).toMatch(/no longer the channel the run changed/i);
    expect(marker.title).toMatch(/a retry would stop at the same change/i);
    expect(marker.title).not.toMatch(/again to retry/i);
    // The confirmed change is still listed with its own sentence.
    expect(marker.title).toMatch(/stream 41 could not be written back to sports hd/i);

    const section = await openDetails(user);
    expect(section).toHaveTextContent(/could not confirm whether it added stream 40 to sports hd/i);
    expect(section).toHaveTextContent(/event sync cleanup on sports hd stays blocked/i);
    expect(within(section).queryByRole('button', { name: 'Retry rollback' })).toBeNull();
  });

  it.each([
    ['fresh_read_failed', /could not be read from dispatcharr/i],
    ['verification_mismatch', /did not read back as it was before the run/i],
    ['write_failed', /the write to dispatcharr or to the journal failed/i],
  ] as const)('offers a retry after %s and says why it is still unconfirmed', async (reason, why) => {
    const user = userEvent.setup();
    mockDataStore.channelPipelineExecutions.push(
      flaggedRun(602, left({ uncertainReason: reason })),
    );

    renderWithProviders(<ChannelPipelineTab />);

    const marker = await screen.findByTestId('rollback-incomplete-marker');
    expect(marker.title).toMatch(/the run could not confirm whether it added stream 40 to sports hd/i);
    expect(marker.title).toMatch(why);
    expect(marker.title).toMatch(/a retry tries again/i);
    expect(marker.title).toMatch(/run rollback again to retry/i);

    const section = await openDetails(user);
    expect(section).toHaveTextContent(why);
    await user.click(within(section).getByRole('button', { name: 'Retry rollback' }));
    expect(await screen.findByRole('dialog', { name: 'Confirm Rollback' })).toBeInTheDocument();
  });

  it('offers a retry for a record from before the resolve, saying what it will do', async () => {
    const user = userEvent.setup();
    mockDataStore.channelPipelineExecutions.push(
      flaggedRun(603, {
        ...left({}),
        streams_not_restored: [
          { channelId: 3, channelName: 'Sports HD', streamId: 41, reason: 'restore_failed', uncertain: true },
        ],
      }),
    );

    renderWithProviders(<ChannelPipelineTab />);

    const marker = await screen.findByTestId('rollback-incomplete-marker');
    expect(marker.title).toMatch(/the run could not confirm whether it removed stream 41 from sports hd/i);
    expect(marker.title).toMatch(/a retry restores the stream as it was before the run/i);
    expect(marker.title).not.toMatch(/would stop at the same change/i);

    const section = await openDetails(user);
    expect(within(section).getByRole('button', { name: 'Retry rollback' })).toBeInTheDocument();
  });

  it('shows the 400 detail and then the stopped record', async () => {
    const user = userEvent.setup();
    const detail =
      'Rollback of execution 604 stopped at an Event Sync change whose outcome the run could not ' +
      'confirm (stream 40 on Sports HD): it is no longer the channel the run changed. ' +
      'Retrying stops at the same change.';
    mockDataStore.channelPipelineExecutions.push(
      createMockChannelPipelineExecution({
        id: 604, status: 'completed', mode: 'execute', has_snapshot: false, is_event_sync: true,
      }),
    );
    server.use(
      http.post('*/channel-pipeline/executions/:id/rollback', () => {
        const run = mockDataStore.channelPipelineExecutions.find((e) => e.id === 604)!;
        run.rollback_incomplete = true;
        run.rollback_not_reverted = left({ uncertainReason: 'identity_changed' });
        return HttpResponse.json({ detail }, { status: 400 });
      }),
    );

    renderWithProviders(<ChannelPipelineTab />);

    const row = (await screen.findAllByTestId('execution-item'))[0];
    await user.click(within(row).getByRole('button', { name: 'Rollback' }));
    const confirm = await screen.findByRole('dialog', { name: 'Confirm Rollback' });
    await user.click(within(confirm).getByRole('button', { name: 'Rollback' }));

    expect(await screen.findByText(detail)).toBeInTheDocument();
    const marker = await screen.findByTestId('rollback-incomplete-marker');
    await waitFor(() => expect(marker.title).toMatch(/a retry would stop at the same change/i));
  });

  it('names an uncertain change in the notice of a retryable 200', async () => {
    const user = userEvent.setup();
    mockDataStore.channelPipelineExecutions.push(
      createMockChannelPipelineExecution({
        id: 605, status: 'completed', mode: 'execute', has_snapshot: false, is_event_sync: true,
      }),
    );
    server.use(
      http.post('*/channel-pipeline/executions/:id/rollback', () =>
        HttpResponse.json({
          success: false, retryable: true, rollback_incomplete: true,
          entities_removed: 0, entities_restored: 0,
          ...left({ uncertainReason: 'fresh_read_failed' }),
        }),
      ),
    );

    renderWithProviders(<ChannelPipelineTab />);

    const row = (await screen.findAllByTestId('execution-item'))[0];
    await user.click(within(row).getByRole('button', { name: 'Rollback' }));
    const confirm = await screen.findByRole('dialog', { name: 'Confirm Rollback' });
    await user.click(within(confirm).getByRole('button', { name: 'Rollback' }));

    expect(
      await screen.findByText(/could not confirm whether it added stream 40 to sports hd/i),
    ).toHaveTextContent(/could not be read from dispatcharr/i);
  });
});

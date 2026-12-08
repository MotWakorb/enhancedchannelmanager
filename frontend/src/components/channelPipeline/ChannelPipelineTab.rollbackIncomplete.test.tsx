/**
 * An incomplete rollback stays visible on the execution after its notice is
 * gone (bead enhancedchannelmanager-hjtln.19).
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

const LEFT = {
  streams_not_restored: [
    { channelId: 3, channelName: 'Sports HD', streamId: 40, reason: 'remove_failed' as const },
  ],
  entities_not_reverted: [
    { entityType: 'channel', entityId: 900, entityName: 'New Sports', reason: 'delete_failed' as const },
  ],
  failed_channels: [],
};

describe('ChannelPipelineTab: incomplete rollback marker (hjtln.19)', () => {
  it('marks a run whose rollback is incomplete, and only that run', async () => {
    mockDataStore.channelPipelineExecutions.push(
      createMockChannelPipelineExecution({
        id: 501, status: 'completed', mode: 'execute', has_snapshot: false,
        rollback_incomplete: true, rollback_not_reverted: LEFT,
      }),
      createMockChannelPipelineExecution({
        id: 502, status: 'completed', mode: 'execute', has_snapshot: false,
        rollback_incomplete: false, rollback_not_reverted: null,
      }),
    );

    renderWithProviders(<ChannelPipelineTab />);

    const rows = await screen.findAllByTestId('execution-item');
    expect(rows).toHaveLength(2);
    const markers = screen.getAllByTestId('rollback-incomplete-marker');
    expect(markers).toHaveLength(1);
    const marker = markers[0];
    expect(marker).toHaveTextContent(/rollback incomplete/i);
    expect(marker).toHaveClass('badge', 'badge-warning');
    // The marker says what was left and how to finish.
    expect(marker.title).toMatch(/2 changes were not reverted/i);
    expect(marker.title).toMatch(/stream 40 is still on sports hd/i);
    expect(marker.title).toMatch(/run rollback again/i);
    // The status is unchanged and the Rollback button is still offered.
    const flaggedRow = rows.find((row) => within(row).queryByTestId('rollback-incomplete-marker'))!;
    expect(within(flaggedRow).getByText('completed')).toBeInTheDocument();
    expect(within(flaggedRow).getByRole('button', { name: 'Rollback' })).toBeInTheDocument();
  });

  it('lists what was left in the run details, with a retry', async () => {
    const user = userEvent.setup();
    mockDataStore.channelPipelineExecutions.push(
      createMockChannelPipelineExecution({
        id: 503, status: 'completed', mode: 'execute', has_snapshot: false,
        rollback_incomplete: true, rollback_not_reverted: LEFT,
      }),
    );

    renderWithProviders(<ChannelPipelineTab />);

    await user.click(await screen.findByRole('button', { name: /view details/i }));
    const details = await screen.findByRole('dialog', { name: 'Execution Details' });
    const section = await within(details).findByRole('region', { name: 'Rollback incomplete' });
    expect(section).toHaveTextContent(/stream 40 is still on sports hd/i);
    expect(section).toHaveTextContent(/the channel new sports could not be deleted/i);

    await user.click(within(section).getByRole('button', { name: 'Retry rollback' }));

    expect(await screen.findByRole('dialog', { name: 'Confirm Rollback' })).toBeInTheDocument();
  });

  it('lists the channels a snapshot restore left, and retries with Undo', async () => {
    const user = userEvent.setup();
    mockDataStore.channelPipelineExecutions.push(
      createMockChannelPipelineExecution({
        id: 504, status: 'completed', mode: 'execute', has_snapshot: true,
        rollback_incomplete: true,
        rollback_not_reverted: {
          streams_not_restored: [], entities_not_reverted: [],
          failed_channels: [{ id: 3, name: 'Sports HD', error: 'Dispatcharr returned HTTP 502' }],
        },
      }),
    );

    renderWithProviders(<ChannelPipelineTab />);

    const marker = await screen.findByTestId('rollback-incomplete-marker');
    expect(marker.title).toMatch(/sports hd could not be restored: dispatcharr returned http 502/i);
    expect(marker.title).toMatch(/run undo this run again/i);

    await user.click(screen.getByRole('button', { name: /view details/i }));
    const details = await screen.findByRole('dialog', { name: 'Execution Details' });
    const section = await within(details).findByRole('region', { name: 'Rollback incomplete' });
    await user.click(within(section).getByRole('button', { name: 'Retry rollback' }));

    expect(await screen.findByRole('dialog', { name: /undo this run|restore/i })).toBeInTheDocument();
  });

  // Review F2: a snapshot run flagged by the surgical Event Sync revert is
  // retried with the same confirmed /rollback, not a full snapshot restore.
  it('retries a surgical-revert record with a confirmed rollback, not a snapshot restore', async () => {
    const user = userEvent.setup();
    const calls: string[] = [];
    server.use(
      http.post('*/channel-pipeline/executions/:id/rollback', ({ request }) => {
        calls.push(request.url);
        return HttpResponse.json({
          success: true, entities_removed: 0, entities_restored: 1,
          surgical_unmerge: true, streams_not_restored: [], entities_not_reverted: [],
        });
      }),
      http.post('*/channel-pipeline/executions/:id/restore-snapshot', ({ request }) => {
        calls.push(request.url);
        return HttpResponse.json({ success: true, removed_channels: 0, restored_channels: 1, failed_channels: [] });
      }),
    );
    mockDataStore.channelPipelineExecutions.push(
      createMockChannelPipelineExecution({
        id: 505, status: 'completed', mode: 'execute', has_snapshot: true, is_event_sync: true,
        rollback_incomplete: true,
        rollback_not_reverted: {
          streams_not_restored: [
            { channelId: 3, channelName: 'Sports HD', streamId: 40, reason: 'remove_failed' },
          ],
          entities_not_reverted: [], failed_channels: [],
        },
      }),
    );

    renderWithProviders(<ChannelPipelineTab />);

    const marker = await screen.findByTestId('rollback-incomplete-marker');
    expect(marker.title).toMatch(/retry rollback in the run details/i);
    expect(marker.title).not.toMatch(/undo this run/i);

    await user.click(screen.getByRole('button', { name: /view details/i }));
    const details = await screen.findByRole('dialog', { name: 'Execution Details' });
    const section = await within(details).findByRole('region', { name: 'Rollback incomplete' });
    await user.click(within(section).getByRole('button', { name: 'Retry rollback' }));
    const confirm = await screen.findByRole('dialog', { name: 'Retry Rollback' });
    expect(confirm).toHaveTextContent(/takes off only the streams this run added/i);
    expect(confirm).toHaveTextContent(/puts back the streams this run removed/i);
    expect(screen.queryByRole('dialog', { name: /undo this run/i })).toBeNull();
    await user.click(within(confirm).getByRole('button', { name: 'Retry rollback' }));

    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]).toMatch(/\/executions\/505\/rollback\?confirm=true$/);
  });

  it('retries a failed_channels record with the snapshot restore', async () => {
    const user = userEvent.setup();
    const calls: string[] = [];
    server.use(
      http.post('*/channel-pipeline/executions/:id/rollback', ({ request }) => {
        calls.push(request.url);
        return HttpResponse.json({ success: true, entities_removed: 0, entities_restored: 0 });
      }),
      http.post('*/channel-pipeline/executions/:id/restore-snapshot', ({ request }) => {
        calls.push(request.url);
        return HttpResponse.json({ success: true, removed_channels: 0, restored_channels: 1, failed_channels: [] });
      }),
    );
    mockDataStore.channelPipelineExecutions.push(
      createMockChannelPipelineExecution({
        id: 506, status: 'completed', mode: 'execute', has_snapshot: true,
        rollback_incomplete: true,
        rollback_not_reverted: {
          streams_not_restored: [], entities_not_reverted: [],
          failed_channels: [{ id: 3, name: 'Sports HD', error: 'Dispatcharr returned HTTP 502' }],
        },
      }),
    );

    renderWithProviders(<ChannelPipelineTab />);

    await user.click(await screen.findByRole('button', { name: /view details/i }));
    const details = await screen.findByRole('dialog', { name: 'Execution Details' });
    const section = await within(details).findByRole('region', { name: 'Rollback incomplete' });
    await user.click(within(section).getByRole('button', { name: 'Retry rollback' }));
    const undo = await screen.findByRole('dialog', { name: 'Undo This Run' });
    await user.click(within(undo).getByTestId('revert-confirm-btn'));

    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]).toMatch(/\/executions\/506\/restore-snapshot/);
  });

  // Review F6: an abandoned or failed run's snapshot button reads
  // "Recover from snapshot", and the marker names that button.
  it('names Recover from snapshot for an abandoned run', async () => {
    mockDataStore.channelPipelineExecutions.push(
      createMockChannelPipelineExecution({
        id: 507, status: 'abandoned', mode: 'execute', has_snapshot: true,
        rollback_incomplete: true,
        rollback_not_reverted: {
          streams_not_restored: [], entities_not_reverted: [],
          failed_channels: [{ id: 3, name: 'Sports HD', error: 'Dispatcharr returned HTTP 502' }],
        },
      }),
    );

    renderWithProviders(<ChannelPipelineTab />);

    const marker = await screen.findByTestId('rollback-incomplete-marker');
    expect(marker.title).toMatch(/run recover from snapshot again/i);
    expect(screen.getByRole('button', { name: /recover from snapshot/i })).toBeInTheDocument();
  });

  // Review F4: the display is capped; the record and the count are not.
  it('shows at most 20 leftovers and counts the rest', async () => {
    const user = userEvent.setup();
    mockDataStore.channelPipelineExecutions.push(
      createMockChannelPipelineExecution({
        id: 508, status: 'completed', mode: 'execute', has_snapshot: false,
        rollback_incomplete: true,
        rollback_not_reverted: {
          streams_not_restored: Array.from({ length: 25 }, (_, i) => ({
            channelId: 3, channelName: 'Sports HD', streamId: 100 + i, reason: 'remove_failed' as const,
          })),
          entities_not_reverted: [], failed_channels: [],
        },
      }),
    );

    renderWithProviders(<ChannelPipelineTab />);

    const marker = await screen.findByTestId('rollback-incomplete-marker');
    expect(marker.title).toMatch(/25 changes were not reverted/i);
    expect(marker.title).toMatch(/stream 119 is still on sports hd/i);
    expect(marker.title).not.toMatch(/stream 120 /i);
    expect(marker.title).toMatch(/and 5 more not shown/i);

    await user.click(screen.getByRole('button', { name: /view details/i }));
    const details = await screen.findByRole('dialog', { name: 'Execution Details' });
    const section = await within(details).findByRole('region', { name: 'Rollback incomplete' });
    expect(section).toHaveTextContent(/stream 119 is still on sports hd/i);
    expect(section).not.toHaveTextContent(/stream 120 /i);
    expect(section).toHaveTextContent(/and 5 more not shown/i);
  });
});

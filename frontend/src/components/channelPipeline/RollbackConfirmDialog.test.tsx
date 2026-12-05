/**
 * RollbackConfirmDialog (bead hjtln.30, UX review item 7): a preview that
 * never answers must not leave Rollback unavailable. After the timeout the
 * dialog shows the failed state, which allows the rollback and offers Retry.
 */
import { describe, it, expect, beforeAll, afterAll, afterEach, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import {
  server,
  resetMockDataStore,
  createMockChannelPipelineExecution,
} from '../../test/mocks/server';
import { RollbackConfirmDialog } from './RollbackConfirmDialog';
import type { ChannelPipelineExecution } from '../../types/channelPipeline';

const execution = () =>
  createMockChannelPipelineExecution({ id: 1, status: 'completed', mode: 'execute' }) as unknown as ChannelPipelineExecution;

beforeAll(() => server.listen({ onUnhandledRequest: 'error' }));
afterEach(() => {
  server.resetHandlers();
  resetMockDataStore();
});
afterAll(() => server.close());

describe('RollbackConfirmDialog', () => {
  it('stops waiting for a preview that never answers and lets the rollback go ahead', async () => {
    const user = userEvent.setup();
    server.use(
      http.get('/api/channel-pipeline/executions/:id/rollback-preview', () => new Promise(() => {})),
    );
    const onConfirm = vi.fn();
    render(
      <RollbackConfirmDialog
        execution={execution()}
        onCancel={vi.fn()}
        onConfirm={onConfirm}
        previewTimeoutMs={50}
      />,
    );
    const dialog = screen.getByRole('dialog', { name: 'Confirm Rollback' });
    const button = within(dialog).getByRole('button', { name: 'Rollback' });
    expect(button).toHaveAttribute('aria-disabled', 'true');

    await waitFor(() => expect(within(dialog).getByRole('alert')).toHaveTextContent(/could not check/i));
    expect(button).toHaveAttribute('aria-disabled', 'false');
    expect(within(dialog).getByRole('button', { name: /retry check/i })).toBeInTheDocument();
    await user.click(button);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('announces a failed check once, in the alert, not also in the status line', async () => {
    server.use(
      http.get('/api/channel-pipeline/executions/:id/rollback-preview', () =>
        HttpResponse.json({ detail: 'boom' }, { status: 500 }),
      ),
    );
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const dialog = screen.getByRole('dialog', { name: 'Confirm Rollback' });
    await waitFor(() => expect(within(dialog).getByRole('alert')).toBeInTheDocument());
    expect(within(dialog).getByRole('status')).toBeEmptyDOMElement();
  });

  it('keeps focus in the dialog, on Rollback, after Retry check', async () => {
    const user = userEvent.setup();
    let calls = 0;
    server.use(
      http.get('/api/channel-pipeline/executions/:id/rollback-preview', () => {
        calls += 1;
        if (calls === 1) return HttpResponse.json({ detail: 'boom' }, { status: 500 });
        return new Promise(() => {});
      }),
    );
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const dialog = screen.getByRole('dialog', { name: 'Confirm Rollback' });
    await user.click(await within(dialog).findByRole('button', { name: /retry check/i }));

    expect(within(dialog).queryByRole('button', { name: /retry check/i })).toBeNull();
    expect(document.activeElement).toBe(within(dialog).getByRole('button', { name: 'Rollback' }));
  });

  it('moves focus into the dialog when it opens', async () => {
    render(
      <RollbackConfirmDialog
        execution={execution()}
        onCancel={vi.fn()}
        onConfirm={vi.fn()}
      />,
    );
    const dialog = screen.getByRole('dialog', { name: 'Confirm Rollback' });
    await waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true));
  });
});

/** Bead 96wbv: channel numbers in the preview, and restored numbers that
 * another channel already uses. */
describe('RollbackConfirmDialog — channel numbers (bead 96wbv)', () => {
  const preview = (overrides: Record<string, unknown>) =>
    server.use(
      http.get('/api/channel-pipeline/executions/:id/rollback-preview', () =>
        HttpResponse.json({
          success: true, execution_id: 1, field_restores_checked: true,
          overwritten_field_changes: [], skipped_field_restores: [],
          number_collisions: [], number_collisions_checked: true,
          ...overrides,
        }),
      ),
    );

  const ready = async () => {
    const dialog = screen.getByRole('dialog', { name: 'Confirm Rollback' });
    await waitFor(() =>
      expect(within(dialog).getByRole('button', { name: 'Rollback' })).toHaveAttribute('aria-disabled', 'false'),
    );
    return dialog;
  };

  it('lists a channel number changed after the run like any other field', async () => {
    preview({
      overwritten_field_changes: [{
        channelId: 3, channelName: 'CNN', field: 'channel_number',
        replacedValue: 555.0, restoredValue: 9, runValue: 130, reason: 'changed_since_run',
      }],
    });
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const dialog = await ready();

    const table = within(dialog).getByRole('table', { name: 'Changed after this run (1)' });
    const cells = within(table).getAllByRole('cell').map((c) => c.textContent);
    expect(cells).toEqual(['channel number', '555', '9']);
  });

  it('warns about a restored number another channel currently uses, in a table', async () => {
    preview({
      number_collisions: [
        { channelId: 3, channelName: 'CNN', number: 105.0, otherChannelId: 77, otherChannelName: 'ESPN' },
        { channelId: 3, channelName: 'CNN', number: 105.0, otherChannelId: 78, otherChannelName: null },
      ],
    });
    const onConfirm = vi.fn();
    const user = userEvent.setup();
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={onConfirm} />);
    const dialog = await ready();

    const table = within(dialog).getByRole('table', { name: 'Number already in use (1)' });
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
      'Channel', 'Restored to', 'Already used by',
    ]);
    expect(within(table).getAllByRole('rowheader').map((h) => h.textContent)).toEqual(['CNN']);
    expect(table).toHaveTextContent('ESPN currently uses 105');
    expect(table).toHaveTextContent('Channel 78 currently uses 105');
    expect(dialog).toHaveTextContent(/Dispatcharr allows two channels to share a number/);
    const summary = document.getElementById(dialog.getAttribute('aria-describedby')!);
    expect(summary).toHaveTextContent('1 restored number is already in use.');

    // A warning, not a block: the rollback can still go ahead.
    await user.click(within(dialog).getByRole('button', { name: 'Rollback' }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('says so when the numbers could not be checked for collisions', async () => {
    preview({ number_collisions_checked: false });
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const dialog = await ready();
    expect(dialog).toHaveTextContent(
      /could not check whether the restored channel numbers are already used by other channels/i,
    );
  });

  it('says nothing about collisions for a rollback that restores no fields', async () => {
    preview({ field_restores_checked: false, number_collisions_checked: false });
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const dialog = await ready();
    expect(dialog).not.toHaveTextContent(/already used by other channels/i);
  });
});

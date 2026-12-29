/**
 * RollbackConfirmDialog (bead hjtln.30, UX review item 7): a preview that
 * never answers must not leave Rollback unavailable. After the timeout the
 * dialog shows the failed state, which allows the rollback and offers Retry.
 */
import { describe, it, expect, beforeAll, afterAll, afterEach, vi } from 'vitest';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import {
  server,
  resetMockDataStore,
  createMockChannelPipelineExecution,
} from '../../test/mocks/server';
import { RollbackConfirmDialog } from './RollbackConfirmDialog';
import { RollbackFieldsResultDialog } from './RollbackFieldsResultDialog';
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
    // The dialog's open-focus runs on the first animation frame (in jsdom a
    // ~16 ms timer). A failed check and the Retry click could finish before
    // that frame, which then moved focus to Cancel (bead 3nr44). Frames run
    // by hand here: the open-focus frame first, as for a real operator, then
    // every frame queued by the time the Retry click has been handled.
    const frames = new Map<number, FrameRequestCallback>();
    let lastFrameId = 0; // ids only increase, so none repeats after a drain
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
      lastFrameId += 1;
      frames.set(lastFrameId, callback);
      return lastFrameId;
    });
    vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((id) => {
      frames.delete(id);
    });
    const runFrames = () =>
      act(() => {
        const due = [...frames.values()];
        frames.clear();
        due.forEach((callback) => callback(performance.now()));
      });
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
    runFrames();
    expect(dialog.contains(document.activeElement)).toBe(true);
    await user.click(await within(dialog).findByRole('button', { name: /retry check/i }));
    runFrames();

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

    // Review round 1 (UX3, UX6): the heading says what it counts, and the
    // cells name the other channel without repeating the number.
    const table = within(dialog).getByRole('table', { name: 'Number already in use (1 channel)' });
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
      'Channel', 'Restored to', 'Already used by',
    ]);
    expect(within(table).getAllByRole('rowheader').map((h) => h.textContent)).toEqual(['CNN']);
    expect(within(table).getAllByRole('cell').map((c) => c.textContent)).toEqual([
      '105', 'ESPN', 'Channel 78',
    ]);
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


/** Review round 1: stream lists, section order, unchecked cues, wording. */
describe('RollbackConfirmDialog — review round 1', () => {
  const preview = (overrides: Record<string, unknown>) =>
    server.use(
      http.get('/api/channel-pipeline/executions/:id/rollback-preview', () =>
        HttpResponse.json({
          success: true, execution_id: 1, field_restores_checked: true,
          overwritten_field_changes: [], skipped_field_restores: [],
          stream_list_changes: [], number_collisions: [], number_collisions_checked: true,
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

  const STREAMS = [
    {
      channelId: 3, channelName: 'CNN', removedStreams: [{ id: 12, name: 'Sky' }, { id: 13 }],
      restoredStreams: [{ id: 11 }], orderOnly: false,
    },
    { channelId: 4, channelName: 'BBC', removedStreams: [], restoredStreams: [], orderOnly: true },
    { channelId: 5, channelName: 'TNT', unread: true },
  ];

  it('lists the stream lists it will replace, and never says nothing will be overwritten', async () => {
    preview({ stream_list_changes: STREAMS });
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const dialog = await ready();

    const table = within(dialog).getByRole('table', { name: 'Stream lists replaced (3)' });
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
      // Confirmation round (UX2): headers say what each column is, in the
      // preview's tense.
      'Channel', 'To take off (added since the run)', 'To put back (removed since the run)',
    ]);
    expect(within(table).getAllByRole('rowheader').map((h) => h.textContent)).toEqual([
      'CNN', 'BBC', 'TNT',
    ]);
    expect(within(table).getAllByRole('cell').map((c) => c.textContent)).toEqual([
      'Sky, stream #13', 'stream #11',
      'Only the order changes; Rollback will restore the order from before the run.',
      'Could not be read, so the list will be replaced without checking.',
    ]);
    const summary = document.getElementById(dialog.getAttribute('aria-describedby')!);
    expect(summary).toHaveTextContent('3 stream lists will be replaced.');
    expect(summary).not.toHaveTextContent(/no later changes/i);
  });

  it('shows the sections in the same order as the results dialog', async () => {
    preview({
      overwritten_field_changes: [{
        channelId: 3, channelName: 'CNN', field: 'tvg_id', replacedValue: 'x',
        restoredValue: 'a', runValue: 'b', reason: 'changed_since_run',
      }],
      skipped_field_restores: [{
        channelId: 4, channelName: 'BBC', field: 'logo_id', previousValue: 5, reason: 'channel_deleted',
      }],
      stream_list_changes: STREAMS.slice(0, 1),
      number_collisions: [{ channelId: 3, channelName: 'CNN', number: 9, otherChannelId: 7, otherChannelName: 'ESPN' }],
    });
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const dialog = await ready();

    expect(within(dialog).getAllByRole('heading', { level: 3 }).map((h) => h.textContent)).toEqual([
      'Cannot be restored (1)',
      'Changed after this run (1)',
      'Stream lists replaced (1)',
      'Number already in use (1 channel)',
    ]);
  });

  it('shows a visible cue when only the duplicate-number check could not run', async () => {
    preview({ number_collisions_checked: false });
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const dialog = await ready();

    const cue = within(dialog).getByTestId('rollback-collisions-unchecked');
    expect(cue).toBeVisible();
    expect(cue).toHaveTextContent(/could not check whether the restored channel numbers are already used/i);
    expect(within(cue).getByText('warning')).toHaveAttribute('aria-hidden', 'true');
  });

  it('warns in the failed-check banner that restored numbers may already be in use', async () => {
    server.use(
      http.get('/api/channel-pipeline/executions/:id/rollback-preview', () =>
        HttpResponse.json({ detail: 'boom' }, { status: 500 }),
      ),
    );
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const dialog = screen.getByRole('dialog', { name: 'Confirm Rollback' });
    await waitFor(() =>
      expect(within(dialog).getByRole('alert')).toHaveTextContent(
        /a restored channel number may already be used by another channel/i,
      ),
    );
    expect(within(dialog).getByRole('alert')).toHaveTextContent(/stream lists/i);
  });

  it('reads "no number" for a collision without a number', async () => {
    preview({
      number_collisions: [{ channelId: 3, channelName: 'CNN', number: null, otherChannelId: 7, otherChannelName: 'ESPN' }],
    });
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const dialog = await ready();
    const table = within(dialog).getByRole('table', { name: 'Number already in use (1 channel)' });
    expect(within(table).getAllByRole('cell')[0]).toHaveTextContent('no number');
  });
});


/** Confirmation round: long stream lists and the results wording. */
describe('Rollback stream lists — confirmation round', () => {
  it('shows at most five stream names, with the rest counted and kept for screen readers and hover', async () => {
    const streams = Array.from({ length: 7 }, (_, i) => ({ id: i + 1, name: `s${i + 1}` }));
    server.use(
      http.get('/api/channel-pipeline/executions/:id/rollback-preview', () =>
        HttpResponse.json({
          success: true, execution_id: 1, field_restores_checked: true,
          overwritten_field_changes: [], skipped_field_restores: [],
          stream_list_changes: [{ channelId: 3, channelName: 'CNN', removedStreams: streams, restoredStreams: [], orderOnly: false }],
          number_collisions: [], number_collisions_checked: true,
        }),
      ),
    );
    render(<RollbackConfirmDialog execution={execution()} onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const dialog = screen.getByRole('dialog', { name: 'Confirm Rollback' });
    const table = await within(dialog).findByRole('table', { name: 'Stream lists replaced (1)' });
    const cell = within(table).getAllByRole('cell')[0];
    const full = 's1, s2, s3, s4, s5, s6, s7';
    expect(within(cell).getByTitle(full)).toBeInTheDocument();
    expect(cell.querySelector('[aria-hidden="true"]')).toHaveTextContent('s1, s2, s3, s4, s5 and 2 more');
    expect(cell.querySelector('.sr-only')).toHaveTextContent(full);
  });

  it('speaks in the past tense after the rollback, with a neutral intro for stream lists alone', () => {
    render(
      <RollbackFieldsResultDialog
        rolledBack
        overwritten={[]}
        skipped={[]}
        streamLists={[
          { channelId: 3, channelName: 'CNN', removedStreams: [{ id: 12 }], restoredStreams: [], orderOnly: false },
          { channelId: 4, channelName: 'BBC', removedStreams: [], restoredStreams: [], orderOnly: true },
        ]}
        onClose={vi.fn()}
      />,
    );
    const results = screen.getByRole('dialog', { name: 'Rollback Results' });
    expect(results).not.toHaveTextContent(/channel fields need your attention/);
    expect(results).toHaveTextContent('The run was rolled back. Review the changes below.');
    const table = within(results).getByRole('table', { name: 'Stream lists replaced (2)' });
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
      'Channel', 'Taken off (added since the run)', 'Put back (removed since the run)',
    ]);
    expect(table).toHaveTextContent('Only the order changed; Rollback restored the order from before the run.');
  });

  it('keeps the field wording when fields are listed', () => {
    render(
      <RollbackFieldsResultDialog
        rolledBack
        overwritten={[]}
        skipped={[{ channelId: 4, channelName: 'BBC', field: 'logo_id', previousValue: 5, reason: 'channel_deleted' }]}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole('dialog', { name: 'Rollback Results' })).toHaveTextContent(
      'The run was rolled back. These channel fields need your attention.',
    );
  });
});

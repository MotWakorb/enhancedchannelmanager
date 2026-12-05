/**
 * RollbackConfirmDialog (bead hjtln.30, UX review item 7): a preview that
 * never answers must not leave Rollback unavailable. After the timeout the
 * dialog shows the failed state, which allows the rollback and offers Retry.
 */
import { describe, it, expect, beforeAll, afterAll, afterEach, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http } from 'msw';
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

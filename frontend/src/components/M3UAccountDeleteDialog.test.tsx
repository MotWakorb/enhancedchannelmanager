/**
 * bead enhancedchannelmanager-h7xxj.1: the M3U account delete confirmation
 * says how many auto-created channels the delete removes.
 *
 * Deleting an account on Dispatcharr 0.35 also deletes every channel
 * Dispatcharr auto-created from it; channels made by hand survive. ECM also
 * deletes the account's channel groups no other account uses. The dialog
 * reads the delete preview and says all of that. An untaken count is
 * "unknown" with its reason, never 0, and the delete stays allowed.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { M3UAccountDeleteDialog } from './M3UAccountDeleteDialog';
import type { M3UAccountDeletePreview } from '../services/api';

vi.mock('../services/api', () => ({
  getM3UAccountDeletePreview: vi.fn(),
}));

import * as api from '../services/api';

const account = { id: 2, name: 'Synthetic Provider A' };

function preview(channels: Partial<M3UAccountDeletePreview['auto_created_channels']>): M3UAccountDeletePreview {
  return {
    account_id: 2,
    account_name: 'Synthetic Provider A',
    auto_created_channels: { status: 'counted', count: 3, sample_names: [], reason: null, ...channels },
    deletes_orphaned_groups: true,
  };
}

function renderDialog(props: Partial<React.ComponentProps<typeof M3UAccountDeleteDialog>> = {}) {
  const onCancel = vi.fn();
  const onConfirm = vi.fn();
  render(<M3UAccountDeleteDialog account={account} onCancel={onCancel} onConfirm={onConfirm} {...props} />);
  return { onCancel, onConfirm };
}

const deleteButton = () => screen.getByRole('button', { name: 'Delete M3U account' });

describe('M3UAccountDeleteDialog (h7xxj.1)', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('states the counted auto-created channels, the hand-made channels and the groups', async () => {
    vi.mocked(api.getM3UAccountDeletePreview).mockResolvedValue(
      preview({ count: 3, sample_names: ['Alpha One', 'Alpha Two', 'Alpha Three'] }),
    );
    renderDialog();

    const status = await screen.findByText(/deletes the 3 channels it auto-created/);
    expect(status).toHaveTextContent('Alpha One, Alpha Two, Alpha Three');
    expect(screen.getByText(/Synthetic Provider A/)).toBeInTheDocument();
    expect(screen.getByText(/Channels you created yourself are kept/)).toBeInTheDocument();
    expect(screen.getByText(/channel groups that no other M3U account uses/)).toBeInTheDocument();
    expect(api.getM3UAccountDeletePreview).toHaveBeenCalledWith(2);
  });

  it('uses the singular for one channel', async () => {
    vi.mocked(api.getM3UAccountDeletePreview).mockResolvedValue(preview({ count: 1, sample_names: ['Alpha One'] }));
    renderDialog();
    expect(await screen.findByText(/deletes the 1 channel it auto-created/)).toBeInTheDocument();
  });

  it('says none when the count is zero', async () => {
    vi.mocked(api.getM3UAccountDeletePreview).mockResolvedValue(preview({ count: 0 }));
    renderDialog();
    expect(await screen.findByText(/auto-created no channels from this account/)).toBeInTheDocument();
  });

  it.each([
    ['unavailable', 'Dispatcharr did not return the count (HTTP 403).'],
    ['unsupported', 'Counting the channels Dispatcharr auto-created from an M3U account needs Dispatcharr 0.35 or later; this Dispatcharr is 0.28.2.'],
  ] as const)('says unknown, never 0, when the count is %s, and still allows the delete', async (status, reason) => {
    vi.mocked(api.getM3UAccountDeletePreview).mockResolvedValue(preview({ status, count: null, reason }));
    const { onConfirm } = renderDialog();

    const line = await screen.findByText(/How many is unknown/);
    expect(line).toHaveTextContent(reason);
    expect(screen.queryByText(/\b0 channels\b/)).not.toBeInTheDocument();
    expect(deleteButton()).not.toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(deleteButton());
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('says unknown when the preview request fails, and still allows the delete', async () => {
    vi.mocked(api.getM3UAccountDeletePreview).mockRejectedValue(new Error('boom'));
    const { onConfirm } = renderDialog();

    expect(await screen.findByText(/How many is unknown/)).toBeInTheDocument();
    fireEvent.click(deleteButton());
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('says unknown when the preview never answers, after the timeout', async () => {
    vi.mocked(api.getM3UAccountDeletePreview).mockReturnValue(new Promise(() => {}));
    const { onConfirm } = renderDialog({ previewTimeoutMs: 20 });

    expect(await screen.findByText(/How many is unknown/)).toBeInTheDocument();
    fireEvent.click(deleteButton());
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('holds the delete while the count is being checked', async () => {
    let resolve: (p: M3UAccountDeletePreview) => void = () => {};
    vi.mocked(api.getM3UAccountDeletePreview).mockReturnValue(new Promise((r) => { resolve = r; }));
    const { onConfirm } = renderDialog();

    expect(screen.getByText(/Checking how many channels/)).toBeInTheDocument();
    expect(deleteButton()).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(deleteButton());
    expect(onConfirm).not.toHaveBeenCalled();

    resolve(preview({ count: 2 }));
    await waitFor(() => expect(deleteButton()).not.toHaveAttribute('aria-disabled', 'true'));
    fireEvent.click(deleteButton());
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('cancels without deleting', async () => {
    vi.mocked(api.getM3UAccountDeletePreview).mockResolvedValue(preview({ count: 3 }));
    const { onCancel, onConfirm } = renderDialog();
    await screen.findByText(/deletes the 3 channels/);
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirm).not.toHaveBeenCalled();
  });
});

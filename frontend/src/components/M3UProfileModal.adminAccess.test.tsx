/**
 * Bead enhancedchannelmanager-f88y3.10: M3U profile writes are admin-only
 * when authentication is enabled. The profile modal ran its saves through a
 * second useAsyncOperation whose error it never rendered, so a refused
 * create, update, toggle or delete did nothing visible at all. The save
 * error now shows in the same banner as a load error, carrying the server's
 * "Admin access required".
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { M3UProfileModal } from './M3UProfileModal';
import * as api from '../services/api';
import { HttpError } from '../services/httpClient';
import type { M3UAccount, M3UAccountProfile } from '../types';

vi.mock('../services/api');

const account = { id: 7, name: 'Provider', max_streams: 2 } as M3UAccount;

const profile: M3UAccountProfile = {
  id: 11,
  name: 'Backup line',
  max_streams: 1,
  is_active: true,
  is_default: false,
  search_pattern: '^(.*)$',
  replace_pattern: '$1',
  expire_date: null,
  status: 'idle',
};

describe('M3UProfileModal: refused writes (bead f88y3.10)', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(api.getM3UProfiles).mockResolvedValue([profile]);
  });

  it('shows the server refusal when a profile toggle is refused with 403', async () => {
    vi.mocked(api.updateM3UProfile).mockRejectedValue(
      new HttpError('Admin access required', 403, 'Admin access required'),
    );
    render(<M3UProfileModal isOpen account={account} onClose={vi.fn()} onSaved={vi.fn()} />);
    await screen.findByText('Backup line');

    fireEvent.click(screen.getByRole('button', { name: 'Deactivate profile' }));

    expect(await screen.findByText('Admin access required')).toBeVisible();
    expect(api.updateM3UProfile).toHaveBeenCalledWith(7, 11, expect.any(Object));
  });

  it('replaces a stale validation error with the newer save refusal', async () => {
    // Security review nit: the banner preferred the validation error, so a
    // refusal after a corrected form stayed hidden behind the old message.
    vi.mocked(api.createM3UProfile).mockRejectedValue(
      new HttpError('Admin access required', 403, 'Admin access required'),
    );
    render(<M3UProfileModal isOpen account={account} onClose={vi.fn()} onSaved={vi.fn()} />);
    await screen.findByText('Backup line');

    fireEvent.click(screen.getByRole('button', { name: /Add Profile/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Save Profile' }));
    expect(await screen.findByText('Profile name is required')).toBeVisible();

    fireEvent.change(screen.getByPlaceholderText(/Premium Account/), {
      target: { value: 'Second line' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save Profile' }));

    expect(await screen.findByText('Admin access required')).toBeVisible();
    expect(screen.queryByText('Profile name is required')).not.toBeInTheDocument();
    expect(api.createM3UProfile).toHaveBeenCalledWith(7, expect.objectContaining({ name: 'Second line' }));
  });
});

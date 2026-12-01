/**
 * Bead enhancedchannelmanager-f88y3.8: the dummy EPG write routes are
 * admin-only when authentication is enabled, and the section still renders
 * their buttons for a signed-in non-admin. A refused write must say why
 * rather than read like a server fault.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { DummyEPGManagerSection } from './DummyEPGManagerSection';
import * as api from '../services/api';
import { HttpError } from '../services/httpClient';
import type { DummyEPGProfile } from '../types';

vi.mock('../services/api', () => ({
  getDummyEPGProfiles: vi.fn(),
  deleteDummyEPGProfile: vi.fn(),
  updateDummyEPGProfile: vi.fn(),
  regenerateDummyEPG: vi.fn(),
}));

vi.mock('./DummyEPGProfileModal', () => ({
  DummyEPGProfileModal: () => null,
}));
vi.mock('./ImportDummyEPGModal', () => ({
  ImportDummyEPGModal: () => null,
}));

// Stable across renders, as the real hook is memoised.
const mockError = vi.fn();
const stableNotifications = { success: vi.fn(), warning: vi.fn(), error: mockError, info: vi.fn() };
vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => stableNotifications,
}));

const refused = () => new HttpError('Admin access required', 403, 'Admin access required');

describe('DummyEPGManagerSection: refused writes', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getDummyEPGProfiles).mockResolvedValue([
      { id: 1, name: 'Sports', enabled: true } as DummyEPGProfile,
    ]);
  });

  it('names the missing role when a delete is refused with 403', async () => {
    const user = userEvent.setup();
    vi.mocked(api.deleteDummyEPGProfile).mockRejectedValue(refused());
    render(<DummyEPGManagerSection />);
    await screen.findByText('Sports');

    await user.click(screen.getByRole('button', { name: 'Delete profile' }));
    const dialog = screen.getByRole('dialog', { name: 'Delete Profile' });
    await user.click(within(dialog).getByRole('button', { name: 'Delete' }));

    expect(mockError).toHaveBeenCalledWith(
      'Failed to delete profile: administrator access is required', 'Dummy EPG',
    );
  });

  it('names the missing role when regenerate is refused with 403', async () => {
    const user = userEvent.setup();
    vi.mocked(api.regenerateDummyEPG).mockRejectedValue(refused());
    render(<DummyEPGManagerSection />);
    await screen.findByText('Sports');

    await user.click(screen.getByRole('button', { name: /Regenerate/ }));

    expect(mockError).toHaveBeenCalledWith(
      'Failed to regenerate XMLTV: administrator access is required', 'Dummy EPG',
    );
  });

  it('keeps the generic message for a non-403 failure', async () => {
    const user = userEvent.setup();
    vi.mocked(api.regenerateDummyEPG).mockRejectedValue(new HttpError('Internal server error', 500));
    render(<DummyEPGManagerSection />);
    await screen.findByText('Sports');

    await user.click(screen.getByRole('button', { name: /Regenerate/ }));

    expect(mockError).toHaveBeenCalledWith('Failed to regenerate XMLTV', 'Dummy EPG');
  });
});

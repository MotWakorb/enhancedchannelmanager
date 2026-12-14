/**
 * Deleting a user is gated by a typed confirmation scoped to that user: the
 * operator types the username before the request is sent (bead
 * enhancedchannelmanager-04c0u.12.2).
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import * as api from '../../services/api';
import type { User } from '../../types';
import { UserManagementSection } from './UserManagementSection';

vi.mock('../../services/api', () => ({
  listUsers: vi.fn(),
  updateUser: vi.fn(),
  deleteUser: vi.fn(),
}));

const notifications = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };
vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => notifications,
}));

function user(id: number, username: string): User {
  return {
    id,
    username,
    email: null,
    display_name: null,
    is_admin: false,
    is_active: true,
    auth_provider: 'local',
    external_id: null,
  };
}

async function renderSection() {
  vi.mocked(api.listUsers).mockResolvedValue({ users: [user(1, 'admin'), user(2, 'synthetic-viewer')] } as never);
  render(<UserManagementSection isAdmin currentUserId={1} />);
  return screen.findByRole('button', { name: 'Delete user synthetic-viewer' });
}

describe('UserManagementSection delete confirmation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    vi.mocked(api.deleteUser).mockResolvedValue(undefined as never);
  });

  it('opens a typed confirmation naming the user instead of a browser prompt', async () => {
    fireEvent.click(await renderSection());

    const dialog = screen.getByRole('dialog', { name: 'Delete User' });
    expect(dialog).toHaveAccessibleDescription(/synthetic-viewer/);
    expect(within(dialog).getByText('synthetic-viewer', { selector: 'label strong' })).toBeInTheDocument();
    expect(window.confirm).not.toHaveBeenCalled();
  });

  it('does not delete until the exact username is typed', async () => {
    fireEvent.click(await renderSection());
    const dialog = screen.getByRole('dialog', { name: 'Delete User' });
    const confirmButton = within(dialog).getByRole('button', { name: 'Delete user' });
    const input = within(dialog).getByLabelText(/Type .* to confirm/);

    expect(confirmButton).toBeDisabled();
    fireEvent.change(input, { target: { value: 'Synthetic-Viewer' } });
    expect(confirmButton).toBeDisabled();
    fireEvent.click(confirmButton);
    expect(api.deleteUser).not.toHaveBeenCalled();

    fireEvent.change(input, { target: { value: 'synthetic-viewer' } });
    expect(confirmButton).toBeEnabled();
    fireEvent.click(confirmButton);

    await waitFor(() => expect(api.deleteUser).toHaveBeenCalledWith(2));
    expect(api.deleteUser).toHaveBeenCalledTimes(1);
  });

  it('sends nothing when the confirmation is cancelled', async () => {
    fireEvent.click(await renderSection());
    const dialog = screen.getByRole('dialog', { name: 'Delete User' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByRole('dialog', { name: 'Delete User' })).not.toBeInTheDocument();
    expect(api.deleteUser).not.toHaveBeenCalled();
  });
});

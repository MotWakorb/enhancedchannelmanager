/**
 * bead enhancedchannelmanager-2qhk4: a new channel profile starts with every
 * channel enabled (the default, today's behaviour) or with none.
 *
 * Starting empty needs Dispatcharr 0.30+. When the connected Dispatcharr
 * cannot do it, the "No channels" choice is shown disabled with the reason,
 * never sent and silently ignored.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { ChannelProfilesListModal } from './ChannelProfilesListModal';
import type { ChannelProfile } from '../types';

vi.mock('../services/api', () => ({
  getChannelProfiles: vi.fn(),
  getChannelProfile: vi.fn(),
  getChannelProfileCreateOptions: vi.fn(),
  createChannelProfile: vi.fn(),
  updateChannelProfile: vi.fn(),
  deleteChannelProfile: vi.fn(),
  updateProfileChannel: vi.fn(),
  bulkUpdateProfileChannels: vi.fn(),
}));

const mockNotifications = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };
vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => mockNotifications,
}));

import * as api from '../services/api';

const SUPPORTED = {
  start_empty: { supported: true, reason: null, dispatcharr_version: '0.35.1', min_dispatcharr_version: '0.30' },
};
const REASON = 'Creating a channel profile with no channels needs Dispatcharr 0.30 or later; this Dispatcharr is 0.28.2.';
const UNSUPPORTED = {
  start_empty: { supported: false, reason: REASON, dispatcharr_version: '0.28.2', min_dispatcharr_version: '0.30' },
};

function renderModal(readOnly = false) {
  return render(
    <ChannelProfilesListModal
      isOpen
      onClose={vi.fn()}
      onSaved={vi.fn()}
      channels={[]}
      channelGroups={[]}
      readOnly={readOnly}
    />,
  );
}

async function createNamed(name: string) {
  fireEvent.change(screen.getByPlaceholderText('New profile name...'), { target: { value: name } });
  fireEvent.click(screen.getByRole('button', { name: 'Create' }));
}

describe('ChannelProfilesListModal: start empty or with every channel (2qhk4)', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
    vi.mocked(api.createChannelProfile).mockImplementation(
      async (data) => ({ id: 9, name: data.name, channels: [] }) as ChannelProfile,
    );
  });

  it('defaults to All channels and sends what it always sent', async () => {
    vi.mocked(api.getChannelProfileCreateOptions).mockResolvedValue(SUPPORTED);
    renderModal();

    const all = await screen.findByRole('radio', { name: 'All channels' });
    expect(all).toBeChecked();
    expect(screen.getByRole('radio', { name: 'No channels' })).not.toBeChecked();

    await createNamed('Kids');
    await waitFor(() => expect(api.createChannelProfile).toHaveBeenCalledWith({ name: 'Kids' }));
  });

  it('sends start_empty when No channels is chosen', async () => {
    vi.mocked(api.getChannelProfileCreateOptions).mockResolvedValue(SUPPORTED);
    renderModal();

    const none = await screen.findByRole('radio', { name: 'No channels' });
    await waitFor(() => expect(none).not.toBeDisabled());
    fireEvent.click(none);
    await createNamed('Kids');
    await waitFor(() => expect(api.createChannelProfile).toHaveBeenCalledWith({ name: 'Kids', start_empty: true }));
  });

  it('shows No channels disabled with the reason on an older Dispatcharr', async () => {
    vi.mocked(api.getChannelProfileCreateOptions).mockResolvedValue(UNSUPPORTED);
    renderModal();

    expect(await screen.findByText(REASON)).toBeInTheDocument();
    const none = screen.getByRole('radio', { name: 'No channels' });
    expect(none).toBeDisabled();
    expect(none).toHaveAccessibleDescription(REASON);
    expect(screen.getByRole('radio', { name: 'All channels' })).toBeChecked();

    await createNamed('Kids');
    await waitFor(() => expect(api.createChannelProfile).toHaveBeenCalledWith({ name: 'Kids' }));
  });

  it('shows No channels disabled with a reason when the check fails', async () => {
    vi.mocked(api.getChannelProfileCreateOptions).mockRejectedValue(new Error('network'));
    renderModal();

    expect(await screen.findByText(/could not check whether/i)).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: 'No channels' })).toBeDisabled();
  });

  it('keeps the choice disabled for a non-admin', async () => {
    vi.mocked(api.getChannelProfileCreateOptions).mockResolvedValue(SUPPORTED);
    renderModal(true);

    const all = await screen.findByRole('radio', { name: 'All channels' });
    expect(all).toBeDisabled();
    expect(screen.getByRole('radio', { name: 'No channels' })).toBeDisabled();
  });
});

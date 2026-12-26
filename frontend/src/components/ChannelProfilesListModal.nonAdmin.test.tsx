/**
 * bead enhancedchannelmanager-5k016: channel profiles are read-only for a
 * non-admin.
 *
 * Channel profiles live in Dispatcharr and are shared by every ECM user, so
 * their create, rename, delete and membership writes are admin-only (bead
 * vrjwg). A non-admin can still open the modal and look at a profile's
 * channels; every control that would change something is disabled, and a
 * notice says why, instead of a refusal after the click.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { ChannelProfilesListModal } from './ChannelProfilesListModal';
import type { Channel, ChannelProfile } from '../types';

vi.mock('../services/api', () => ({
  getChannelProfiles: vi.fn(),
  getChannelProfile: vi.fn(),
  createChannelProfile: vi.fn(),
  updateChannelProfile: vi.fn(),
  deleteChannelProfile: vi.fn(),
  updateProfileChannel: vi.fn(),
  bulkUpdateProfileChannels: vi.fn(),
}));

// One stable object: a new one per render would re-run the modal's load effect.
const mockNotifications = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };
vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => mockNotifications,
}));

import * as api from '../services/api';

const profile: ChannelProfile = { id: 1, name: 'Kids Profile', channels: [10] };

const channels: Channel[] = [
  {
    id: 10, channel_number: 1, name: 'Cartoon Network', channel_group_id: null,
    tvg_id: null, tvc_guide_stationid: null, epg_data_id: null, streams: [],
    stream_profile_id: null, uuid: 'u1', logo_id: null, auto_created: false,
    auto_created_by: null, auto_created_by_name: null,
  },
];

function renderModal(readOnly: boolean) {
  return render(
    <ChannelProfilesListModal
      isOpen
      onClose={vi.fn()}
      onSaved={vi.fn()}
      channels={channels}
      channelGroups={[]}
      readOnly={readOnly}
    />,
  );
}

describe('ChannelProfilesListModal — read-only for a non-admin (5k016)', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(api.getChannelProfiles).mockResolvedValue([profile]);
    vi.mocked(api.getChannelProfile).mockResolvedValue(profile);
  });

  it('disables create, rename and delete and shows the notice', async () => {
    renderModal(true);
    await screen.findByText('Kids Profile');

    expect(screen.getByTestId('channel-profiles-admin-only-notice')).toHaveTextContent(
      'Only an administrator can change channel profiles.',
    );
    expect(screen.getByPlaceholderText('New profile name...')).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Create' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Rename' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Delete profile' })).toBeDisabled();
    // Looking at a profile's channels is still allowed.
    expect(screen.getByRole('button', { name: 'Manage channels' })).not.toBeDisabled();
  });

  it('lets a non-admin view a profile\'s channels but not change them', async () => {
    renderModal(true);
    fireEvent.click(await screen.findByText('Kids Profile'));
    await screen.findByText('Cartoon Network');

    expect(screen.getByTestId('channel-profiles-admin-only-notice')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Enable Visible' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Disable Visible' })).toBeDisabled();
    for (const box of screen.getAllByRole('checkbox')) {
      if (box.closest('.hide-disabled-checkbox')) continue; // a view filter, not a write
      expect(box).toBeDisabled();
    }
    expect(screen.getByRole('button', { name: /Save Changes/ })).toBeDisabled();
  });

  it('keeps every control enabled for an admin', async () => {
    renderModal(false);
    await screen.findByText('Kids Profile');

    expect(screen.queryByTestId('channel-profiles-admin-only-notice')).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText('New profile name...')).not.toBeDisabled();
    expect(screen.getByRole('button', { name: 'Rename' })).not.toBeDisabled();
    expect(screen.getByRole('button', { name: 'Delete profile' })).not.toBeDisabled();

    fireEvent.click(screen.getByText('Kids Profile'));
    await waitFor(() => screen.getByText('Cartoon Network'));
    expect(screen.getByRole('button', { name: 'Enable Visible' })).not.toBeDisabled();
  });
});

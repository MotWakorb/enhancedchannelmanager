/**
 * Unit tests for StreamProfilesListModal (enhancedchannelmanager-hq3de.j).
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { StreamProfilesListModal } from './StreamProfilesListModal';
import type { StreamProfile } from '../types';

vi.mock('../services/api', () => ({
  createStreamProfile: vi.fn(),
  getLockedStreamProfileReport: vi.fn(),
}));

const mockSuccess = vi.fn();
const mockError = vi.fn();
vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => ({ success: mockSuccess, error: mockError, warning: vi.fn(), info: vi.fn() }),
}));

import * as api from '../services/api';

const existingProfile: StreamProfile = {
  id: 1, name: 'Default', command: 'ffmpeg', parameters: '-i {streamUrl}', is_active: true, locked: false,
};

const cleanReport = { profiles: [], basis: 'locked_not_built_in', guide: 'guide-ref', message: null };

describe('StreamProfilesListModal', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getLockedStreamProfileReport).mockResolvedValue(cleanReport);
  });

  describe('locked profiles left by earlier restores (enhancedchannelmanager-owwh7)', () => {
    const message =
      "Dispatcharr has 1 locked stream profile that is not one of its built-in profiles: 'Restored HEVC' (id 9).";

    it('shows the report message, naming the profile, in a warning banner', async () => {
      vi.mocked(api.getLockedStreamProfileReport).mockResolvedValue({
        ...cleanReport,
        profiles: [{ id: 9, name: 'Restored HEVC', reason: 'not_built_in' }],
        message,
      });

      render(<StreamProfilesListModal streamProfiles={[existingProfile]} onClose={vi.fn()} onChanged={vi.fn()} />);

      const banner = await screen.findByRole('status');
      expect(banner).toHaveClass('modal-warning-banner');
      expect(banner).toHaveTextContent(message);
    });

    it('shows no banner when every locked profile is built in', async () => {
      render(<StreamProfilesListModal streamProfiles={[existingProfile]} onClose={vi.fn()} onChanged={vi.fn()} />);

      await waitFor(() => expect(api.getLockedStreamProfileReport).toHaveBeenCalledTimes(1));
      expect(screen.queryByRole('status')).not.toBeInTheDocument();
    });

    it('still lists profiles when the report cannot be read', async () => {
      vi.mocked(api.getLockedStreamProfileReport).mockRejectedValue(new Error('offline'));

      render(<StreamProfilesListModal streamProfiles={[existingProfile]} onClose={vi.fn()} onChanged={vi.fn()} />);

      await waitFor(() => expect(api.getLockedStreamProfileReport).toHaveBeenCalledTimes(1));
      expect(screen.getByText('Default')).toBeInTheDocument();
      expect(screen.queryByRole('status')).not.toBeInTheDocument();
      expect(mockError).not.toHaveBeenCalled();
    });
  });

  it('shows an empty state when there are no stream profiles', () => {
    render(<StreamProfilesListModal streamProfiles={[]} onClose={vi.fn()} onChanged={vi.fn()} />);
    expect(screen.getByText(/no stream profiles yet/i)).toBeInTheDocument();
  });

  it('lists existing stream profiles', () => {
    render(<StreamProfilesListModal streamProfiles={[existingProfile]} onClose={vi.fn()} onChanged={vi.fn()} />);
    expect(screen.getByText('Default')).toBeInTheDocument();
    expect(screen.getByText('ffmpeg')).toBeInTheDocument();
    expect(screen.getByText('Active')).toBeInTheDocument();
  });

  it('opens the create form and disables Create Profile until name+command are set', () => {
    render(<StreamProfilesListModal streamProfiles={[]} onClose={vi.fn()} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByText('New Stream Profile'));

    const createBtn = screen.getByRole('button', { name: 'Create Profile' });
    expect(createBtn).toBeDisabled();

    fireEvent.change(screen.getByPlaceholderText('e.g., FFmpeg Transcode'), { target: { value: 'Custom' } });
    expect(createBtn).toBeDisabled();

    fireEvent.change(screen.getByPlaceholderText('e.g., ffmpeg'), { target: { value: 'streamlink' } });
    expect(createBtn).toBeEnabled();
  });

  it('creates a profile and calls onChanged', async () => {
    vi.mocked(api.createStreamProfile).mockResolvedValue({
      id: 2, name: 'Custom', command: 'streamlink', parameters: '', is_active: true, locked: false,
    });
    const onChanged = vi.fn();

    render(<StreamProfilesListModal streamProfiles={[]} onClose={vi.fn()} onChanged={onChanged} />);
    fireEvent.click(screen.getByText('New Stream Profile'));
    fireEvent.change(screen.getByPlaceholderText('e.g., FFmpeg Transcode'), { target: { value: 'Custom' } });
    fireEvent.change(screen.getByPlaceholderText('e.g., ffmpeg'), { target: { value: 'streamlink' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create Profile' }));

    await waitFor(() => {
      expect(api.createStreamProfile).toHaveBeenCalledWith({
        name: 'Custom', command: 'streamlink', parameters: '', is_active: true,
      });
      expect(onChanged).toHaveBeenCalled();
    });
  });

  it('surfaces an error notification when creation fails', async () => {
    vi.mocked(api.createStreamProfile).mockRejectedValue(new Error('Dispatcharr rejected the profile'));

    render(<StreamProfilesListModal streamProfiles={[]} onClose={vi.fn()} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByText('New Stream Profile'));
    fireEvent.change(screen.getByPlaceholderText('e.g., FFmpeg Transcode'), { target: { value: 'Custom' } });
    fireEvent.change(screen.getByPlaceholderText('e.g., ffmpeg'), { target: { value: 'streamlink' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create Profile' }));

    await waitFor(() => {
      expect(mockError).toHaveBeenCalledWith('Dispatcharr rejected the profile', 'Stream Profiles');
    });
  });

  it('Cancel hides the create form without calling the API', () => {
    render(<StreamProfilesListModal streamProfiles={[]} onClose={vi.fn()} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByText('New Stream Profile'));
    fireEvent.change(screen.getByPlaceholderText('e.g., FFmpeg Transcode'), { target: { value: 'Custom' } });

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByPlaceholderText('e.g., FFmpeg Transcode')).not.toBeInTheDocument();
    expect(api.createStreamProfile).not.toHaveBeenCalled();
  });
});

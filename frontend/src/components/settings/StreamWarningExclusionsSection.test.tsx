/**
 * Bead enhancedchannelmanager-r8wd3: Settings → Channel Defaults lists the
 * groups the channels-without-streams warning skips, saves each change, and
 * shows (and lets an admin dismiss) entries ECM dropped.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { StreamWarningExclusionsSection } from './StreamWarningExclusionsSection';
import type { ChannelGroup } from '../../types';

vi.mock('../../services/api', async () => {
  const actual = await vi.importActual<typeof import('../../services/api')>('../../services/api');
  return {
    ...actual,
    getChannelGroups: vi.fn(),
    getStreamWarningExclusions: vi.fn(),
    updateStreamWarningExclusions: vi.fn(),
  };
});

import * as api from '../../services/api';

const groups = [
  { id: 12, name: 'Synth Events' },
  { id: 13, name: 'Synth News' },
] as unknown as ChannelGroup[];

beforeEach(() => {
  vi.mocked(api.getChannelGroups).mockResolvedValue(groups);
  vi.mocked(api.getStreamWarningExclusions).mockResolvedValue({
    groups: [{ id: 12, name: 'Synth Events' }],
    dropped: [],
  });
  vi.mocked(api.updateStreamWarningExclusions).mockReset();
});

describe('StreamWarningExclusionsSection', () => {
  it('shows the excluded groups and saves a change immediately', async () => {
    vi.mocked(api.updateStreamWarningExclusions).mockResolvedValue({
      groups: [{ id: 12, name: 'Synth Events' }, { id: 13, name: 'Synth News' }],
      dropped: [],
    });
    const user = userEvent.setup();
    render(<StreamWarningExclusionsSection />);
    const trigger = await screen.findByRole('button', { name: /warning skips \(1\)/ });
    await user.click(trigger);
    await user.click(await screen.findByRole('checkbox', { name: /Synth News/ }));
    await waitFor(() =>
      expect(api.updateStreamWarningExclusions).toHaveBeenCalledWith({ group_ids: [12, 13] }),
    );
    expect(await screen.findByRole('button', { name: /warning skips \(2\)/ })).toBeInTheDocument();
  });

  it('shows dropped entries with the reason and dismisses them', async () => {
    vi.mocked(api.getStreamWarningExclusions).mockResolvedValue({
      groups: [],
      dropped: [{ id: 9, name: 'Old Events', reason: 'No channel group named "Old Events" exists in Dispatcharr.' }],
    });
    vi.mocked(api.updateStreamWarningExclusions).mockResolvedValue({ groups: [], dropped: [] });
    const user = userEvent.setup();
    render(<StreamWarningExclusionsSection />);
    const notice = await screen.findByTestId('stream-warning-dropped');
    expect(notice).toHaveTextContent('Old Events');
    expect(notice).toHaveTextContent('exists in Dispatcharr');
    await user.click(screen.getByRole('button', { name: 'Dismiss' }));
    await waitFor(() => expect(api.updateStreamWarningExclusions).toHaveBeenCalledWith({ dismiss_dropped: true }));
    await waitFor(() => expect(screen.queryByTestId('stream-warning-dropped')).not.toBeInTheDocument());
  });

  it('is read-only for a non-admin', async () => {
    render(<StreamWarningExclusionsSection readOnly />);
    expect(await screen.findByText('Only an administrator can change this list.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /warning skips \(1\)/ })).toBeDisabled();
  });

  it('says why a save failed and keeps the list as it was', async () => {
    vi.mocked(api.updateStreamWarningExclusions).mockRejectedValue(
      new Error('No channel group with id 13 exists in Dispatcharr. Nothing was changed.'),
    );
    const user = userEvent.setup();
    render(<StreamWarningExclusionsSection />);
    await user.click(await screen.findByRole('button', { name: /warning skips \(1\)/ }));
    await user.click(await screen.findByRole('checkbox', { name: /Synth News/ }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Nothing was changed');
    expect(screen.getByRole('button', { name: /warning skips \(1\)/ })).toBeInTheDocument();
  });
});

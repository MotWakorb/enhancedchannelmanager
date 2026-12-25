/**
 * DummyEPGProfileModal: an edit typed the moment the editor appears is kept
 * (bead enhancedchannelmanager-e5inp).
 *
 * Edit fetches the full profile before it opens the editor, so the editor
 * opens from an async update. Its prefill used to run in an effect after the
 * form was on screen and wiped anything typed in between.
 */
import { describe, expect, it, vi } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import { DummyEPGProfileModal } from './DummyEPGProfileModal';
import { actAsItAppears, OpensAsync, typeNatively } from '../test/utils/dialogOpenRace';
import type { DummyEPGProfile } from '../types';

vi.mock('../services/api', () => ({
  getChannelGroups: vi.fn().mockResolvedValue([]),
  previewDummyEPGBatch: vi.fn(),
  createDummyEPGProfile: vi.fn(),
  updateDummyEPGProfile: vi.fn(),
}));

const profile = {
  id: 8,
  name: 'Sports Events',
  enabled: true,
  channel_group_ids: [],
  substitution_pairs: [],
  name_source: 'channel',
  stream_index: 1,
  pattern_variants: [],
} as unknown as DummyEPGProfile;

describe('DummyEPGProfileModal opening (bead e5inp)', () => {
  it('keeps a name typed before the prefill would have run', async () => {
    const stop = actAsItAppears('input#depName', (input) => typeNatively(input, 'Renamed Events'));
    try {
      render(
        <OpensAsync
          dialog={(open) => (
            <DummyEPGProfileModal isOpen={open} profile={profile} onClose={vi.fn()} onSave={vi.fn()} />
          )}
        />,
      );
      const name = await screen.findByLabelText(/Name/, { selector: 'input#depName' });
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      await waitFor(() => expect(name).toHaveValue('Renamed Events'));
    } finally {
      stop();
    }
  });

  it('prefills the profile when it opens', async () => {
    render(<DummyEPGProfileModal isOpen profile={profile} onClose={vi.fn()} onSave={vi.fn()} />);
    expect(screen.getByLabelText(/Name/, { selector: 'input#depName' })).toHaveValue('Sports Events');
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  });
});

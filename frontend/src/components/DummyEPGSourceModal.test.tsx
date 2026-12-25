/**
 * DummyEPGSourceModal: an edit typed the moment the editor appears is kept
 * (bead enhancedchannelmanager-e5inp).
 *
 * Edit fetches the full source before it opens the editor, so the editor
 * opens from an async update. Its prefill used to run in an effect after the
 * form was on screen and wiped anything typed in between.
 */
import { describe, expect, it, vi } from 'vitest';
import { screen, render, waitFor, act } from '@testing-library/react';
import { DummyEPGSourceModal } from './DummyEPGSourceModal';
import { actAsItAppears, OpensAsync, typeNatively } from '../test/utils/dialogOpenRace';
import type { EPGSource } from '../types';

vi.mock('../services/api', () => ({
  previewDummyEPG: vi.fn().mockResolvedValue(null),
}));

const source = {
  id: 3,
  name: 'Legacy Dummy',
  source_type: 'dummy',
  is_active: true,
  custom_properties: { title_pattern: '(?<title>.*)' },
} as unknown as EPGSource;

describe('DummyEPGSourceModal opening (bead e5inp)', () => {
  it('keeps a name typed before the prefill would have run', async () => {
    const stop = actAsItAppears('input#name', (input) => typeNatively(input, 'Renamed Dummy'));
    try {
      render(
        <OpensAsync
          dialog={(open) => (
            <DummyEPGSourceModal isOpen={open} source={source} onClose={vi.fn()} onSave={vi.fn()} />
          )}
        />,
      );
      const name = await screen.findByLabelText(/Name/, { selector: 'input#name' });
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      await waitFor(() => expect(name).toHaveValue('Renamed Dummy'));
    } finally {
      stop();
    }
  });

  it('prefills the source when it opens', () => {
    render(<DummyEPGSourceModal isOpen source={source} onClose={vi.fn()} onSave={vi.fn()} />);
    expect(screen.getByLabelText(/Name/, { selector: 'input#name' })).toHaveValue('Legacy Dummy');
  });
});

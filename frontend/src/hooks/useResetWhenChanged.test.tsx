/**
 * useResetWhenChanged: the reset lands in the same render as the new key, so
 * an input given the moment a dialog appears is never wiped by a reset that
 * arrives afterwards (bead enhancedchannelmanager-e5inp).
 */
import { useEffect, useState } from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { useResetWhenChanged } from './useResetWhenChanged';
import { actAsItAppears, OpensAsync } from '../test/utils/dialogOpenRace';

function Box({ open, id, viaEffect = false }: { open: boolean; id: number; viaEffect?: boolean }) {
  const [checked, setChecked] = useState(false);
  // The old pattern, kept here as the control the hook is measured against.
  useEffect(() => {
    if (viaEffect && open) setChecked(false);
  }, [viaEffect, open, id]);
  useResetWhenChanged([open, id], () => {
    if (!viaEffect && open) setChecked(false);
  });
  if (!open) return null;
  return (
    <label>
      <input type="checkbox" checked={checked} onChange={(e) => setChecked(e.target.checked)} />
      Include
    </label>
  );
}

async function clickAsAsyncDialogOpens(viaEffect: boolean) {
  const stop = actAsItAppears<HTMLInputElement>('input[type="checkbox"]', (box) => box.click());
  try {
    render(<OpensAsync dialog={(open) => <Box open={open} id={1} viaEffect={viaEffect} />} />);
    return await screen.findByLabelText('Include');
  } finally {
    stop();
  }
}

describe('useResetWhenChanged', () => {
  it('keeps a click given as a dialog opened by an async update appears', async () => {
    expect(await clickAsAsyncDialogOpens(false)).toBeChecked();
  });

  it('control: the same click is lost when the reset is an effect', async () => {
    expect(await clickAsAsyncDialogOpens(true)).not.toBeChecked();
  });

  it('resets when the key changes and not when it is passed again', () => {
    const { rerender } = render(<Box open id={1} />);
    fireEvent.click(screen.getByLabelText('Include'));
    rerender(<Box open id={1} />);
    expect(screen.getByLabelText('Include')).toBeChecked();
    rerender(<Box open id={2} />);
    expect(screen.getByLabelText('Include')).not.toBeChecked();
  });

  it('runs on the first render, as a mount effect would', () => {
    function Prefilled() {
      const [name, setName] = useState('');
      useResetWhenChanged([7], () => setName('Seven'));
      return <span>{name}</span>;
    }
    render(<Prefilled />);
    expect(screen.getByText('Seven')).toBeInTheDocument();
  });
});

import { useRef } from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { useOwnedDialog } from './useOwnedDialog';

function Dialog({ withInitial }: { withInitial: boolean }) {
  const fieldRef = useRef<HTMLInputElement>(null);
  const { containerRef } = useOwnedDialog(true, withInitial ? fieldRef : undefined);
  return (
    <div ref={containerRef}>
      <button>Close</button>
      <input aria-label="Name" ref={fieldRef} />
    </div>
  );
}

describe('useOwnedDialog initialFocusRef', () => {
  it('focuses the given field instead of the first control', async () => {
    render(<Dialog withInitial />);
    await waitFor(() => expect(screen.getByLabelText('Name')).toHaveFocus());
  });

  it('still focuses the first control without one', async () => {
    render(<Dialog withInitial={false} />);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Close' })).toHaveFocus());
  });
});

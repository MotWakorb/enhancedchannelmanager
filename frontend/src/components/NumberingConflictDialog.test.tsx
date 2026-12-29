/**
 * NumberingConflictDialog: an answer is never wiped after the operator gives it
 * (bead enhancedchannelmanager-h2b95).
 *
 * The dialog clears its answers whenever the set of conflicts changes, because
 * an answer about a number that has since moved must not carry over. It used
 * to do that in a `useEffect`, which runs AFTER the dialog is already on
 * screen. An answer given in that gap (React had painted the radios but not
 * yet run the effect, which happens when the page is busy) was recorded and
 * then wiped by the late reset: the radio went blank and Apply stayed
 * disabled. That is how `App.reconcileDropNotice.test.tsx` flaked in CI.
 */
import { useLayoutEffect, useState } from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { NumberingConflictDialog } from './NumberingConflictDialog';
import type { NumberingConflict } from '../utils/channelNumberConcurrency';

function conflict(overrides: Partial<NumberingConflict> = {}): NumberingConflict {
  return {
    kind: 'number-changed',
    channelId: 11,
    name: 'ESPN',
    baselineNumber: 9,
    serverNumber: 12,
    proposedNumber: 50,
    operationIds: ['op-1'],
    operationDescriptions: ['Renumber ESPN'],
    fromRangeAssignment: false,
    ...overrides,
  };
}

const applyButton = () => screen.getByRole('button', { name: 'Apply With These Choices' });
const takeTheirs = () => screen.getByLabelText(/Keep the server’s/) as HTMLInputElement;

describe('NumberingConflictDialog answers', () => {
  it('keeps an answer given the moment the dialog appears, before its effects have run', () => {
    // The layout effect below runs after the dialog's DOM is committed and
    // before its passive effects, which is exactly the window a click lands in
    // when the page is busy. It answers there, as the operator would.
    function OpensThenAnswersAtOnce() {
      const [open, setOpen] = useState(false);
      useLayoutEffect(() => {
        if (open) takeTheirs().click();
      }, [open]);
      return (
        <>
          <button onClick={() => setOpen(true)}>Open</button>
          <NumberingConflictDialog
            isOpen={open}
            conflicts={open ? [conflict()] : []}
            onReconcile={vi.fn()}
            onKeepEditing={vi.fn()}
          />
        </>
      );
    }
    render(<OpensThenAnswersAtOnce />);

    fireEvent.click(screen.getByRole('button', { name: 'Open' }));

    expect(takeTheirs()).toBeChecked();
    expect(applyButton()).toBeEnabled();
  });

  it('applies the answer the operator gave', () => {
    const onReconcile = vi.fn();
    render(
      <NumberingConflictDialog
        isOpen
        conflicts={[conflict()]}
        onReconcile={onReconcile}
        onKeepEditing={vi.fn()}
      />,
    );
    expect(applyButton()).toBeDisabled();

    fireEvent.click(takeTheirs());
    fireEvent.click(applyButton());

    expect(onReconcile).toHaveBeenCalledWith([
      { channelId: 11, choice: 'take-theirs', baselineNumber: 9, serverNumber: 12 },
    ]);
  });

  it('asks again when the server number moves after an answer', () => {
    const props = { isOpen: true, onReconcile: vi.fn(), onKeepEditing: vi.fn() };
    const { rerender } = render(<NumberingConflictDialog {...props} conflicts={[conflict()]} />);
    fireEvent.click(takeTheirs());
    expect(applyButton()).toBeEnabled();

    rerender(<NumberingConflictDialog {...props} conflicts={[conflict({ serverNumber: 14 })]} />);

    expect(takeTheirs()).not.toBeChecked();
    expect(applyButton()).toBeDisabled();
  });

  it('keeps an answer when the same conflicts are passed again', () => {
    const props = { isOpen: true, onReconcile: vi.fn(), onKeepEditing: vi.fn() };
    const { rerender } = render(<NumberingConflictDialog {...props} conflicts={[conflict()]} />);
    fireEvent.click(takeTheirs());

    rerender(<NumberingConflictDialog {...props} conflicts={[conflict()]} />);

    expect(takeTheirs()).toBeChecked();
    expect(applyButton()).toBeEnabled();
  });

  it('starts blank when the dialog is reopened for new conflicts', () => {
    const props = { onReconcile: vi.fn(), onKeepEditing: vi.fn() };
    const { rerender } = render(
      <NumberingConflictDialog {...props} isOpen conflicts={[conflict()]} />,
    );
    fireEvent.click(takeTheirs());
    rerender(<NumberingConflictDialog {...props} isOpen={false} conflicts={[]} />);

    rerender(<NumberingConflictDialog {...props} isOpen conflicts={[conflict({ serverNumber: 14 })]} />);

    expect(takeTheirs()).not.toBeChecked();
    expect(applyButton()).toBeDisabled();
  });
});

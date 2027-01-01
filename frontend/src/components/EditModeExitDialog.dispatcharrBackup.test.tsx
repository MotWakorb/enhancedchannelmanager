/**
 * Bead ppx8o: Apply All touching 50 or more channels was NOT applied because
 * the Dispatcharr backup ECM takes first failed. The dialog says why and
 * offers the one explicit way on.
 */
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { EditModeExitDialog } from './EditModeExitDialog';
import type { EditModeSummary } from '../types';

const summary = { totalOperations: 60, totalChanges: 60 } as unknown as EditModeSummary;
const MESSAGE = 'The bulk channel edit (60 channels) was not started: ECM could not take a Dispatcharr backup first. Dispatcharr reported that the backup failed.';

function renderFailure(onProceed = vi.fn(), onAck = vi.fn()) {
  render(
    <EditModeExitDialog
      isOpen
      summary={summary}
      onApply={vi.fn()}
      onDiscard={vi.fn()}
      onKeepEditing={vi.fn()}
      commitFailure={{
        keepEditing: true, applied: 0, failed: 0, messages: [MESSAGE],
        dispatcharrBackupFailure: { message: MESSAGE, reason: 'Dispatcharr reported that the backup failed.' },
      }}
      onAcknowledgeFailure={onAck}
      onApplyWithoutDispatcharrBackup={onProceed}
    />,
  );
  return { onProceed, onAck };
}

describe('EditModeExitDialog: Dispatcharr backup failed', () => {
  it('says nothing was applied and why', () => {
    renderFailure();
    expect(screen.getByRole('heading', { name: 'Changes Were Not Applied' })).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent(MESSAGE);
    expect(screen.getByText(/still staged/)).toBeInTheDocument();
  });

  it('offers Apply without a backup, and Keep editing as the default', () => {
    const { onProceed, onAck } = renderFailure();
    const keep = screen.getByRole('button', { name: 'Keep editing' });
    expect(keep).toHaveFocus();
    fireEvent.click(screen.getByRole('button', { name: 'Apply without a Dispatcharr backup' }));
    expect(onProceed).toHaveBeenCalledTimes(1);
    fireEvent.click(keep);
    expect(onAck).toHaveBeenCalledTimes(1);
  });
});

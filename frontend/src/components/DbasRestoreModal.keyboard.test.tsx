/**
 * Keyboard and focus access for the two DBAS restore dialogs (bead
 * enhancedchannelmanager-04c0u.12.3): focus moves into the dialog when it
 * opens, Tab and Shift+Tab stay inside it, Escape closes it and focus returns
 * to the control that opened it, and the upload drop zone can be operated
 * without a mouse.
 *
 * Initial focus is placed on the first animation frame, so the frame queue is
 * stubbed and flushed explicitly instead of waiting on jsdom's real timer.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';

vi.mock('../services/api', () => ({
  getSettings: vi.fn(),
  startDbasRestore: vi.fn(),
  restoreDbasBackupSaved: vi.fn(),
  getTaskHistory: vi.fn(),
}));

vi.mock('../hooks/useRestoreProgress', () => ({
  useRestoreProgress: () => ({
    progress: null, stageNumber: 1, totalStages: 13, stageLabel: 'Pre-flight',
    itemCurrent: 0, itemTotal: 0, percentage: 0, status: 'idle',
    isRunning: false, isError: false, isComplete: false, error: null,
    stopPolling: vi.fn(),
  }),
}));
vi.mock('../hooks/useNavigateAwayGuard', () => ({ useNavigateAwayGuard: () => {} }));

import * as api from '../services/api';
import { DbasRestoreModal } from './DbasRestoreModal';
import { DbasRestoreSavedModal } from './DbasRestoreSavedModal';

const FILENAME = 'ecm-backup-2026-01-01_000000.zip';

let frames: FrameRequestCallback[] = [];

function flushFrames() {
  const queued = frames;
  frames = [];
  act(() => {
    queued.forEach((callback) => callback(0));
  });
}

function Host({ variant }: { variant: 'upload' | 'saved' }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>Open restore</button>
      {open && variant === 'upload' && <DbasRestoreModal onClose={() => setOpen(false)} />}
      {open && variant === 'saved' && (
        <DbasRestoreSavedModal filename={FILENAME} onClose={() => setOpen(false)} />
      )}
    </>
  );
}

function openFromButton(variant: 'upload' | 'saved') {
  render(<Host variant={variant} />);
  const opener = screen.getByRole('button', { name: 'Open restore' });
  opener.focus();
  fireEvent.click(opener);
  expect(frames.length, 'requestAnimationFrame stub must have captured the focus frame').toBeGreaterThan(0);
  flushFrames();
  return { opener, dialog: screen.getByRole('dialog') };
}

function focusableIn(dialog: HTMLElement): HTMLElement[] {
  return Array.from(
    dialog.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ),
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  frames = [];
  vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
    frames.push(callback);
    return frames.length;
  });
  vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => {});
  vi.mocked(api.getSettings).mockResolvedValue({ url: '' } as never);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe.each(['upload', 'saved'] as const)('DBAS restore dialog focus (%s)', (variant) => {
  it('moves focus into the dialog when it opens', async () => {
    const { dialog } = openFromButton(variant);

    expect(dialog).toContainElement(document.activeElement as HTMLElement);
    await waitFor(() => expect(api.getSettings).toHaveBeenCalled());
  });

  it('wraps Tab from the last control to the first, and Shift+Tab from the first to the last', async () => {
    const { dialog } = openFromButton(variant);
    const controls = focusableIn(dialog);
    const first = controls[0];
    const last = controls[controls.length - 1];
    expect(controls.length).toBeGreaterThan(1);

    last.focus();
    fireEvent.keyDown(last, { key: 'Tab' });
    expect(document.activeElement).toBe(first);

    fireEvent.keyDown(first, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(last);
    await waitFor(() => expect(api.getSettings).toHaveBeenCalled());
  });

  it('closes on Escape and returns focus to the control that opened it', async () => {
    const { opener } = openFromButton(variant);

    fireEvent.keyDown(document, { key: 'Escape' });

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(document.activeElement).toBe(opener);
    await waitFor(() => expect(api.getSettings).toHaveBeenCalled());
  });
});

describe('DBAS upload drop zone keyboard access', () => {
  it('is a focusable, named button that receives focus when the dialog opens', async () => {
    const { dialog } = openFromButton('upload');
    const dropZone = screen.getByRole('button', { name: /choose a backup artifact/i });

    expect(dialog).toContainElement(dropZone);
    expect(dropZone).toHaveAttribute('tabindex', '0');
    expect(dropZone).toHaveAccessibleName(expect.not.stringContaining('upload_file'));
    expect(document.activeElement).toBe(dropZone);
    await waitFor(() => expect(api.getSettings).toHaveBeenCalled());
  });

  it.each(['Enter', ' '])('opens the .zip file picker on %j and accepts the chosen file', async (key) => {
    const picked: HTMLInputElement[] = [];
    vi.spyOn(HTMLInputElement.prototype, 'click').mockImplementation(function (this: HTMLInputElement) {
      picked.push(this);
    });
    openFromButton('upload');
    const dropZone = screen.getByRole('button', { name: /choose a backup artifact/i });

    fireEvent.keyDown(dropZone, { key });

    expect(picked).toHaveLength(1);
    expect(picked[0].type).toBe('file');
    expect(picked[0].accept).toBe('.zip');

    const file = new File([new TextEncoder().encode('PKpayload')], 'keyboard.zip', { type: 'application/zip' });
    Object.defineProperty(picked[0], 'files', { value: [file] });
    await act(async () => {
      picked[0].onchange?.(new Event('change'));
    });
    expect(await screen.findByText('keyboard.zip')).toBeInTheDocument();
  });

  it('ignores other keys', async () => {
    const click = vi.spyOn(HTMLInputElement.prototype, 'click').mockImplementation(() => {});
    openFromButton('upload');

    fireEvent.keyDown(screen.getByRole('button', { name: /choose a backup artifact/i }), { key: 'a' });

    expect(click).not.toHaveBeenCalled();
    await waitFor(() => expect(api.getSettings).toHaveBeenCalled());
  });
});

describe('DBAS restore dialog accessible names', () => {
  it('groups the preview/apply choice as a named radio group', async () => {
    openFromButton('upload');
    const dropZone = screen.getByRole('button', { name: /choose a backup artifact/i });
    const file = new File([new TextEncoder().encode('PKpayload')], 'named.zip', { type: 'application/zip' });
    fireEvent.drop(dropZone, { dataTransfer: { files: [file] } });

    const group = await screen.findByRole('radiogroup', { name: 'Restore mode' });
    const preview = screen.getByRole('radio', { name: /Preview \(dry run\)/ });
    const apply = screen.getByRole('radio', { name: /^Apply/ });
    expect(group).toContainElement(preview);
    expect(group).toContainElement(apply);
    expect(preview).toHaveAttribute('name', apply.getAttribute('name'));
    expect(preview.getAttribute('name')).toBeTruthy();
  });

  it('keeps icon ligature text out of the error message', async () => {
    openFromButton('upload');
    const dropZone = screen.getByRole('button', { name: /choose a backup artifact/i });
    const notZip = new File(['x'], 'notes.txt', { type: 'text/plain' });
    fireEvent.drop(dropZone, { dataTransfer: { files: [notZip] } });

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Please select a .zip backup artifact');
    expect(alert.querySelector('.material-icons')).toHaveAttribute('aria-hidden', 'true');
  });
});

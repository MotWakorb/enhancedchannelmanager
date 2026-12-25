/**
 * Bead enhancedchannelmanager-3an9o. SettingsModal fetches the stored
 * settings after it opens and then writes them into its fields, so anything
 * typed before the fetch answered was overwritten. The connection fields
 * depend on each other (the auth method decides which credentials apply, and
 * a passed connection test covers the whole set), so a typed value merged
 * with late-loaded ones could leave a form whose test no longer matched what
 * Save would send. The fields and Test Connection are therefore disabled
 * until the load settles; a failed load enables them with the defaults, so a
 * first run is never locked out.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import { SettingsModal } from './SettingsModal';
import { OpensAsync, actAsItAppears, typeNatively } from '../test/utils/dialogOpenRace';

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>();
  return {
    ...actual,
    getSettings: vi.fn(),
    testConnection: vi.fn(),
    saveSettings: vi.fn(),
  };
});

vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));

import * as api from '../services/api';

type Settings = Awaited<ReturnType<typeof api.getSettings>>;
const STORED_URL = 'http://dispatcharr.local:9191';
const STORED = {
  url: STORED_URL,
  auth_method: 'password',
  username: 'stored-admin',
} as unknown as Settings;

function deferredSettings() {
  let resolve!: (value: Settings) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<Settings>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  vi.mocked(api.getSettings).mockReturnValue(promise);
  return { promise, resolve, reject };
}

function connectionControls() {
  return [
    screen.getByLabelText('Dispatcharr URL'),
    screen.getByLabelText('Username'),
    screen.getByLabelText('Password'),
    screen.getByRole('tab', { name: /username & password/i }),
    screen.getByRole('tab', { name: /api key/i }),
    screen.getByRole('button', { name: 'Test Connection' }),
  ];
}

describe('SettingsModal: the settings load and early input (3an9o)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('a keystroke as the dialog appears is not overwritten by the late load', async () => {
    const load = deferredSettings();
    let disabledAsItAppeared: boolean | null = null;
    const stop = actAsItAppears<HTMLInputElement>('#url', (input) => {
      disabledAsItAppeared = input.disabled;
      // A real keystroke cannot reach a disabled input.
      if (!input.disabled) typeNatively(input, 'http://typed.example:9191');
    });
    try {
      render(
        <OpensAsync
          dialog={(open) => <SettingsModal isOpen={open} onClose={vi.fn()} onSaved={vi.fn()} />}
        />,
      );
      await screen.findByLabelText('Dispatcharr URL');
    } finally {
      stop();
    }

    expect(disabledAsItAppeared).toBe(true);
    await act(async () => {
      load.resolve(STORED);
      await load.promise;
    });
    expect(screen.getByLabelText('Dispatcharr URL')).toHaveValue(STORED_URL);
  });

  it('disables the connection fields and Test Connection until the load settles', async () => {
    const load = deferredSettings();
    render(<SettingsModal isOpen onClose={vi.fn()} onSaved={vi.fn()} />);

    for (const control of connectionControls()) expect(control).toBeDisabled();

    await act(async () => {
      load.resolve(STORED);
      await load.promise;
    });
    for (const control of connectionControls()) expect(control).toBeEnabled();
    expect(screen.getByLabelText('Username')).toHaveValue('stored-admin');
  });

  it('enables the fields with the defaults when the load fails', async () => {
    const load = deferredSettings();
    render(<SettingsModal isOpen onClose={vi.fn()} onSaved={vi.fn()} />);

    await act(async () => {
      load.reject(new Error('backend down'));
      await load.promise.catch(() => undefined);
    });

    for (const control of connectionControls()) expect(control).toBeEnabled();
    expect(screen.getByLabelText('Dispatcharr URL')).toHaveValue('');
  });

  it('a re-open waits for its own load, not a late answer from the previous one', async () => {
    const first = deferredSettings();
    const { rerender } = render(<SettingsModal isOpen onClose={vi.fn()} onSaved={vi.fn()} />);
    rerender(<SettingsModal isOpen={false} onClose={vi.fn()} onSaved={vi.fn()} />);
    const second = deferredSettings();
    rerender(<SettingsModal isOpen onClose={vi.fn()} onSaved={vi.fn()} />);

    await act(async () => {
      first.resolve({ ...STORED, username: 'from-the-first-open' } as Settings);
      await first.promise;
    });
    expect(screen.getByLabelText('Username')).toBeDisabled();
    expect(screen.getByLabelText('Username')).toHaveValue('');

    await act(async () => {
      second.resolve(STORED);
      await second.promise;
    });
    await waitFor(() => expect(screen.getByLabelText('Username')).toBeEnabled());
    expect(screen.getByLabelText('Username')).toHaveValue('stored-admin');
  });
});

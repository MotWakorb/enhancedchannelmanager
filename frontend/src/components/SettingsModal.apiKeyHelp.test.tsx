/**
 * Bead enhancedchannelmanager-ys384. The API Key help text told operators to
 * look under "Account -> API Keys" in Dispatcharr, a path that does not exist.
 * The real path (and the wording docs/user_guide connect-dispatcharr.md uses) is:
 * username at the bottom of the sidebar -> User dialog -> "API & XC" tab ->
 * "Generate API Key".
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { SettingsModal } from './SettingsModal';

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>();
  return {
    ...actual,
    getSettings: vi.fn(),
  };
});

vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));

import * as api from '../services/api';

describe('SettingsModal API Key help text', () => {
  beforeEach(() => {
    vi.mocked(api.getSettings).mockResolvedValue({
      url: 'http://dispatcharr.local:9191',
      auth_method: 'password',
      username: 'admin',
    } as unknown as Awaited<ReturnType<typeof api.getSettings>>);
  });

  it('gives the real Dispatcharr path and not the nonexistent Account -> API Keys page', async () => {
    const { container } = render(<SettingsModal isOpen onClose={vi.fn()} onSaved={vi.fn()} />);
    await waitFor(() => expect(api.getSettings).toHaveBeenCalled());

    await userEvent.click(screen.getByRole('tab', { name: 'API Key' }));

    const hint = container.querySelector('.setup-hint');
    expect(hint?.textContent).toContain('Recommended for Dispatcharr 0.23.0+.');
    expect(hint?.textContent).toContain('click your username at the bottom of the sidebar');
    expect(hint?.textContent).toContain('User');
    expect(hint?.textContent).toContain('API & XC');
    expect(hint?.textContent).toContain('Generate API Key');
    expect(container.textContent).not.toMatch(/Account\s*(→|->|>)\s*API Keys/);
  });
});

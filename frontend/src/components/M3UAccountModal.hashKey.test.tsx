/**
 * M3UAccountModal — stream identity fields (bead enhancedchannelmanager-p85z2).
 *
 * The Advanced section chooses which fields identify the account's streams
 * (Dispatcharr's hash_key), or the global default. On edit, a changed field
 * set needs a confirmation that states the rehash and its effect before the
 * save is sent. On older Dispatcharr the control is disabled with the reason.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { M3UAccountModal } from './M3UAccountModal';
import type { M3UAccount } from '../types';

vi.mock('../services/api', () => ({
  createM3UAccount: vi.fn(),
  updateM3UAccount: vi.fn(),
  refreshM3UAccount: vi.fn(),
  uploadM3UFile: vi.fn(),
  getM3UAccountOptions: vi.fn(),
}));

import * as api from '../services/api';

const EFFECT =
  'Dispatcharr recomputes the identity of every stream of this account at once (this account only). '
  + 'Dispatcharr then merges them, deleting one.';

function options(supported = true, reason: string | null = null) {
  return {
    hash_key: {
      supported,
      reason,
      dispatcharr_version: supported ? '0.35.1' : '0.32.0',
      min_dispatcharr_version: '0.33',
      fields: ['name', 'url', 'tvg_id', 'm3u_id', 'group'],
      global_default: 'url',
      effect: EFFECT,
    },
    refresh_account_info: { supported, reason, dispatcharr_version: null, min_dispatcharr_version: '0.35' },
  };
}

function account(hashKey: string | null): M3UAccount {
  return {
    id: 7,
    name: 'Synthetic Provider',
    server_url: 'http://provider.example/get.php',
    file_path: null,
    server_group: null,
    max_streams: 0,
    is_active: true,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: null,
    user_agent: null,
    profiles: [],
    locked: false,
    channel_groups: [],
    refresh_interval: 24,
    custom_properties: null,
    account_type: 'STD',
    username: null,
    password_configured: false,
    stale_stream_days: 7,
    priority: 0,
    status: 'success',
    last_message: null,
    enable_vod: false,
    auto_enable_new_groups_live: true,
    auto_enable_new_groups_vod: false,
    auto_enable_new_groups_series: false,
    hash_key: hashKey,
  } as M3UAccount;
}

const PROPS = { isOpen: true, onClose: vi.fn(), onSaved: vi.fn(), serverGroups: [] };

async function rendered(acc: M3UAccount | null) {
  render(<M3UAccountModal {...PROPS} account={acc} />);
  await waitFor(() => expect(api.getM3UAccountOptions).toHaveBeenCalled());
}

describe('M3UAccountModal — stream identity fields', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getM3UAccountOptions).mockResolvedValue(options() as never);
    vi.mocked(api.updateM3UAccount).mockResolvedValue({} as never);
    vi.mocked(api.createM3UAccount).mockResolvedValue({ id: 9 } as never);
    vi.mocked(api.refreshM3UAccount).mockResolvedValue(undefined as never);
  });

  it('shows the global default with its current value and the account override', async () => {
    await rendered(account('tvg_id,name'));
    const custom = await screen.findByRole('radio', { name: 'Choose fields for this account' });
    await waitFor(() => expect(custom).not.toBeDisabled());
    expect(custom).toBeChecked();
    expect(screen.getByRole('radio', { name: /global default \(currently url\)/ })).not.toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Name' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'TVG ID' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'URL' })).not.toBeChecked();
  });

  it('does not imply it cleans up existing duplicates', async () => {
    await rendered(account(null));
    await waitFor(() => expect(screen.getByRole('radio', { name: /global default/ })).not.toBeDisabled());
    expect(screen.getByTestId('m3u-hash-key-section').textContent).toMatch(
      /does not remove duplicate streams that already exist/,
    );
  });

  it('asks for confirmation, stating the rehash and its effect, before saving a change', async () => {
    await rendered(account('tvg_id,name'));
    const url = await screen.findByRole('checkbox', { name: 'URL' });
    await waitFor(() => expect(url).not.toBeDisabled());
    fireEvent.click(url);
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

    const confirm = await screen.findByTestId('m3u-rehash-confirm');
    expect(confirm.textContent).toContain('from tvg_id,name to name,url,tvg_id');
    expect(confirm.textContent).toContain(EFFECT);
    expect(api.updateM3UAccount).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Rehash streams and save' }));
    await waitFor(() => expect(api.updateM3UAccount).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.updateM3UAccount).mock.calls[0][1]).toMatchObject({ hash_key: 'name,url,tvg_id' });
  });

  it('Back leaves the confirmation without saving', async () => {
    await rendered(account('url'));
    const global = await screen.findByRole('radio', { name: /global default/ });
    await waitFor(() => expect(global).not.toBeDisabled());
    fireEvent.click(global);
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
    await screen.findByTestId('m3u-rehash-confirm');
    fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    expect(screen.queryByTestId('m3u-rehash-confirm')).toBeNull();
    expect(api.updateM3UAccount).not.toHaveBeenCalled();
  });

  it('returning to the global default sends null after confirmation', async () => {
    await rendered(account('url'));
    const global = await screen.findByRole('radio', { name: /global default/ });
    await waitFor(() => expect(global).not.toBeDisabled());
    fireEvent.click(global);
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Rehash streams and save' }));
    await waitFor(() => expect(api.updateM3UAccount).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.updateM3UAccount).mock.calls[0][1]).toMatchObject({ hash_key: null });
  });

  it('an unchanged field set saves without confirmation and without hash_key', async () => {
    await rendered(account('tvg_id,name'));
    await waitFor(() => expect(screen.getByRole('checkbox', { name: 'URL' })).not.toBeDisabled());
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
    await waitFor(() => expect(api.updateM3UAccount).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId('m3u-rehash-confirm')).toBeNull();
    expect(vi.mocked(api.updateM3UAccount).mock.calls[0][1]).not.toHaveProperty('hash_key');
  });

  it('refuses an empty selection', async () => {
    await rendered(account('url'));
    const url = await screen.findByRole('checkbox', { name: 'URL' });
    await waitFor(() => expect(url).not.toBeDisabled());
    fireEvent.click(url);
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
    expect(await screen.findByText(/Choose at least one field/)).toBeInTheDocument();
    expect(api.updateM3UAccount).not.toHaveBeenCalled();
  });

  it('create sends hash_key only when fields are chosen, with no confirmation', async () => {
    await rendered(null);
    fireEvent.change(screen.getByLabelText('Account Name'), { target: { value: 'New One' } });
    fireEvent.change(screen.getByLabelText('M3U URL'), { target: { value: 'http://provider.example/x.m3u' } });
    const custom = screen.getByRole('radio', { name: 'Choose fields for this account' });
    await waitFor(() => expect(custom).not.toBeDisabled());
    fireEvent.click(custom);
    fireEvent.click(screen.getByRole('checkbox', { name: /M3U account/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Create Account' }));
    await waitFor(() => expect(api.createM3UAccount).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.createM3UAccount).mock.calls[0][0]).toMatchObject({ hash_key: 'url,m3u_id' });
  });

  it('create on the global default sends no hash_key', async () => {
    await rendered(null);
    fireEvent.change(screen.getByLabelText('Account Name'), { target: { value: 'New One' } });
    fireEvent.change(screen.getByLabelText('M3U URL'), { target: { value: 'http://provider.example/x.m3u' } });
    await waitFor(() => expect(screen.getByRole('radio', { name: /global default/ })).not.toBeDisabled());
    fireEvent.click(screen.getByRole('button', { name: 'Create Account' }));
    await waitFor(() => expect(api.createM3UAccount).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.createM3UAccount).mock.calls[0][0]).not.toHaveProperty('hash_key');
  });

  it('on older Dispatcharr the control is disabled with the reason, and saves still work', async () => {
    const reason = 'Choosing which fields identify streams needs Dispatcharr 0.33 or later; this one is 0.32.0.';
    vi.mocked(api.getM3UAccountOptions).mockResolvedValue(options(false, reason) as never);
    await rendered(account('url'));
    expect(await screen.findByTestId('m3u-hash-key-unavailable')).toHaveTextContent(reason);
    expect(screen.getByRole('radio', { name: 'Choose fields for this account' })).toBeDisabled();
    expect(screen.getByRole('radio', { name: /global default/ })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
    await waitFor(() => expect(api.updateM3UAccount).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.updateM3UAccount).mock.calls[0][1]).not.toHaveProperty('hash_key');
  });

  it('when the options cannot be read the control is disabled with that reason', async () => {
    vi.mocked(api.getM3UAccountOptions).mockRejectedValue(new Error('network'));
    await rendered(account(null));
    expect(await screen.findByTestId('m3u-hash-key-unavailable')).toHaveTextContent(/could not read/);
    expect(screen.getByRole('radio', { name: /global default/ })).toBeDisabled();
  });
});

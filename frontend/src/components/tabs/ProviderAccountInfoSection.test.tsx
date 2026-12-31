/**
 * Provider account info section (bead enhancedchannelmanager-h7xxj.2).
 *
 * Reads what Dispatcharr stored on load, never refreshes by itself, refreshes
 * one profile only when the operator presses Refresh (pending, then updated),
 * warns as expiry nears, and shows unknown distinct from 0 and from expired.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within, act } from '@testing-library/react';
import { ProviderAccountInfoSection, expiryText } from './ProviderAccountInfoSection';
import * as api from '../../services/api';
import type { ProviderProfileAccountInfo } from '../../services/api';

vi.mock('../../services/api');

function profile(overrides: Partial<ProviderProfileAccountInfo> = {}): ProviderProfileAccountInfo {
  return {
    profile_id: 5,
    profile_name: 'Synth XC Default',
    is_active: true,
    is_default: true,
    refreshed_at: '2026-12-31T01:00:00Z',
    provider_status: 'Active',
    authenticated: true,
    is_trial: false,
    expires_at: '2027-01-30T01:00:00Z',
    expiry: 'ok',
    days_until_expiry: 29,
    max_connections: 2,
    active_connections: 0,
    ...overrides,
  };
}

function listing(profiles: ProviderProfileAccountInfo[], supported = true) {
  return {
    refresh: {
      supported,
      reason: supported ? null : 'Refreshing account info needs Dispatcharr 0.35 or later; this one is 0.34.0.',
      dispatcharr_version: supported ? '0.35.1' : '0.34.0',
      min_dispatcharr_version: '0.35',
    },
    expiry_warning_days: 7,
    accounts: [{ account_id: 3, account_name: 'Synth XC', is_active: true, profiles }],
  };
}

describe('ProviderAccountInfoSection', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('reads stored info once on load and never refreshes by itself', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(api.getProviderAccountInfo).mockResolvedValue(listing([profile()]));
    render(<ProviderAccountInfoSection />);
    const row = await screen.findByTestId('provider-account-info-3:5');
    expect(within(row).getByText('0 / 2')).toBeInTheDocument();
    expect(row.textContent).toContain('Active');
    await act(async () => {
      vi.advanceTimersByTime(10 * 60 * 1000);
    });
    expect(api.getProviderAccountInfo).toHaveBeenCalledTimes(1);
    expect(api.refreshProviderAccountInfo).not.toHaveBeenCalled();
  });

  it('shows unknown distinct from 0 and never refreshed as Never', async () => {
    vi.mocked(api.getProviderAccountInfo).mockResolvedValue(listing([
      profile({
        expiry: 'unknown', expires_at: null, days_until_expiry: null,
        max_connections: null, active_connections: null, refreshed_at: null, provider_status: null,
      }),
    ]));
    render(<ProviderAccountInfoSection />);
    const row = await screen.findByTestId('provider-account-info-3:5');
    expect(within(row).getByText('Unknown / Unknown')).toBeInTheDocument();
    expect(within(row).getByText('Never')).toBeInTheDocument();
    expect(row.textContent).not.toContain('Expired');
    expect(within(row).queryByRole('alert')).toBeNull();
  });

  it('warns as expiry nears and when expired', async () => {
    vi.mocked(api.getProviderAccountInfo).mockResolvedValue(listing([
      profile({ profile_id: 5, expiry: 'soon', days_until_expiry: 3 }),
      profile({ profile_id: 6, profile_name: 'Second', expiry: 'expired', days_until_expiry: -2 }),
    ]));
    render(<ProviderAccountInfoSection />);
    const soon = await screen.findByTestId('provider-account-info-3:5');
    expect(within(soon).getByRole('alert').textContent).toMatch(/in 3 days; within 7 days/);
    const expired = screen.getByTestId('provider-account-info-3:6');
    expect(within(expired).getByRole('alert').textContent).toMatch(/Expired/);
  });

  it('refresh shows pending, then updated with the new values', async () => {
    vi.mocked(api.getProviderAccountInfo).mockResolvedValue(listing([profile()]));
    let resolve!: (v: api.ProviderAccountInfoRefreshResult) => void;
    vi.mocked(api.refreshProviderAccountInfo).mockReturnValue(new Promise((r) => { resolve = r; }));
    render(<ProviderAccountInfoSection />);
    const row = await screen.findByTestId('provider-account-info-3:5');
    fireEvent.click(within(row).getByRole('button', { name: /Refresh account info/ }));
    expect(within(row).getByRole('status').textContent).toMatch(/Asking the provider/);
    expect(within(row).getByRole('button', { name: /Refresh account info/ })).toBeDisabled();
    expect(api.refreshProviderAccountInfo).toHaveBeenCalledWith(3, 5);
    await act(async () => {
      resolve({
        status: 'updated', requested_at: '2026-12-31T12:00:00Z', account_id: 3,
        account_name: 'Synth XC', profile: profile({ active_connections: 1 }),
      });
    });
    await waitFor(() => expect(within(row).getByRole('status').textContent).toBe('Updated'));
    expect(within(row).getByText('1 / 2')).toBeInTheDocument();
  });

  it('a refresh Dispatcharr has not reported yet says so', async () => {
    vi.mocked(api.getProviderAccountInfo).mockResolvedValue(listing([profile()]));
    vi.mocked(api.refreshProviderAccountInfo).mockResolvedValue({
      status: 'pending', requested_at: '2026-12-31T12:00:00Z', account_id: 3,
      account_name: 'Synth XC', profile: profile(),
    });
    render(<ProviderAccountInfoSection />);
    const row = await screen.findByTestId('provider-account-info-3:5');
    fireEvent.click(within(row).getByRole('button', { name: /Refresh account info/ }));
    await waitFor(() => expect(within(row).getByRole('status').textContent).toMatch(/not reported the result yet/));
  });

  it('a failed refresh shows the reason', async () => {
    vi.mocked(api.getProviderAccountInfo).mockResolvedValue(listing([profile()]));
    vi.mocked(api.refreshProviderAccountInfo).mockRejectedValue(new Error('Dispatcharr could not be reached.'));
    render(<ProviderAccountInfoSection />);
    const row = await screen.findByTestId('provider-account-info-3:5');
    fireEvent.click(within(row).getByRole('button', { name: /Refresh account info/ }));
    await waitFor(() => expect(within(row).getByRole('status').textContent).toBe('Dispatcharr could not be reached.'));
  });

  it('on older Dispatcharr refresh is disabled with the reason, and stored info still shows', async () => {
    vi.mocked(api.getProviderAccountInfo).mockResolvedValue(listing([profile()], false));
    render(<ProviderAccountInfoSection />);
    expect(await screen.findByTestId('provider-account-info-unsupported')).toHaveTextContent('0.35 or later');
    const row = screen.getByTestId('provider-account-info-3:5');
    expect(within(row).getByRole('button', { name: /Refresh account info/ })).toBeDisabled();
    expect(within(row).getByText('0 / 2')).toBeInTheDocument();
  });

  it('says when there are no Xtream Codes accounts', async () => {
    vi.mocked(api.getProviderAccountInfo).mockResolvedValue({ ...listing([]), accounts: [] });
    render(<ProviderAccountInfoSection />);
    expect(await screen.findByText('No Xtream Codes M3U accounts.')).toBeInTheDocument();
  });

  it('expiryText distinguishes none from unknown', () => {
    expect(expiryText(profile({ expiry: 'none', expires_at: null }), 7)).toBe('No expiry date');
    expect(expiryText(profile({ expiry: 'unknown', expires_at: null }), 7)).toBe('Unknown');
  });
});

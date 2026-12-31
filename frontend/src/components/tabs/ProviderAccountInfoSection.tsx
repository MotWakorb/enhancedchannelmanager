/**
 * Provider account info (bead enhancedchannelmanager-h7xxj.2).
 *
 * Expiry and connection limits of every Xtream Codes M3U account's profiles,
 * as Dispatcharr last stored them. Admin-only: ProvidersPanel renders this only
 * for an admin. The backend returns an allow-list of fields, never the
 * provider username, password or URL.
 *
 * Asking the provider again is operator-triggered only: each refresh spends
 * one of the provider's connections, so nothing here refreshes on load or on
 * a timer. The page load reads what Dispatcharr already stored. A refresh
 * shows pending, then updated (or still pending when Dispatcharr has not
 * reported the result yet).
 *
 * Unknown is never shown as 0: a null count reads "Unknown", and an account
 * the provider never answered for reads "Unknown" expiry, distinct from
 * "No expiry" (the provider answered without a date) and "Expired".
 */
import { useCallback, useEffect, useState } from 'react';
import * as api from '../../services/api';
import type {
  ProviderAccountInfoResponse,
  ProviderProfileAccountInfo,
} from '../../services/api';
import { logger } from '../../utils/logger';

type RefreshState = 'pending' | 'updated' | 'still-pending' | 'failed';

function profileKey(accountId: number, profileId: number): string {
  return `${accountId}:${profileId}`;
}

function formatWhen(iso: string | null): string {
  if (!iso) return 'Never';
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? 'Unknown' : date.toLocaleString();
}

function formatCount(value: number | null): string {
  return value === null || value === undefined ? 'Unknown' : String(value);
}

// eslint-disable-next-line react-refresh/only-export-components -- pure helper co-located with its only component; exported for its unit test
export function expiryText(profile: ProviderProfileAccountInfo, warningDays: number): string {
  const date = profile.expires_at ? new Date(profile.expires_at).toLocaleDateString() : null;
  const days = profile.days_until_expiry;
  switch (profile.expiry) {
    case 'expired':
      return `Expired${date ? ` ${date}` : ''}`;
    case 'soon':
      return `${date} (in ${days} day${days === 1 ? '' : 's'}; within ${warningDays} days)`;
    case 'ok':
      return `${date} (in ${days} days)`;
    case 'none':
      return 'No expiry date';
    default:
      return 'Unknown';
  }
}

function refreshStatusText(state: RefreshState | undefined): string {
  switch (state) {
    case 'pending':
      return 'Asking the provider…';
    case 'updated':
      return 'Updated';
    case 'still-pending':
      return 'Requested; Dispatcharr has not reported the result yet';
    default:
      return '';
  }
}

export function ProviderAccountInfoSection() {
  const [data, setData] = useState<ProviderAccountInfoResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState<Record<string, RefreshState>>({});
  const [refreshErrors, setRefreshErrors] = useState<Record<string, string>>({});

  const load = useCallback(async () => {
    try {
      const result = await api.getProviderAccountInfo();
      setData(result ?? null);
      setLoadError(null);
    } catch (err) {
      logger.warn('Could not read provider account info:', err);
      setLoadError(err instanceof Error ? err.message : 'Could not read provider account info.');
    }
  }, []);

  // One read of what Dispatcharr stored. This never contacts the provider.
  useEffect(() => {
    void load();
  }, [load]);

  const replaceProfile = (accountId: number, profile: ProviderProfileAccountInfo) => {
    setData((current) =>
      current
        ? {
            ...current,
            accounts: current.accounts.map((account) =>
              account.account_id !== accountId
                ? account
                : {
                    ...account,
                    profiles: account.profiles.map((p) =>
                      p.profile_id === profile.profile_id ? profile : p,
                    ),
                  },
            ),
          }
        : current,
    );
  };

  const refresh = async (accountId: number, profileId: number) => {
    const key = profileKey(accountId, profileId);
    setRefreshing((s) => ({ ...s, [key]: 'pending' }));
    setRefreshErrors((s) => {
      const next = { ...s };
      delete next[key];
      return next;
    });
    try {
      const result = await api.refreshProviderAccountInfo(accountId, profileId);
      if (result?.profile) replaceProfile(accountId, result.profile);
      setRefreshing((s) => ({ ...s, [key]: result?.status === 'updated' ? 'updated' : 'still-pending' }));
    } catch (err) {
      setRefreshing((s) => ({ ...s, [key]: 'failed' }));
      setRefreshErrors((s) => ({
        ...s,
        [key]: err instanceof Error ? err.message : 'The refresh failed.',
      }));
    }
  };

  const accounts = data?.accounts ?? [];
  const support = data?.refresh;
  const warningDays = data?.expiry_warning_days ?? 7;

  return (
    <div className="chart-section provider-account-info" data-testid="provider-account-info">
      <div className="chart-toolbar">
        <h4 className="chart-title">Provider accounts</h4>
      </div>
      <p className="chart-description">
        Expiry and connection limits Xtream Codes providers report for each M3U profile.
        Refreshing asks the provider and uses one of its connections, so it only happens when
        you press Refresh.
      </p>
      {loadError && (
        <div className="error-state" role="alert">{loadError}</div>
      )}
      {support && !support.supported && (
        <p className="chart-description" data-testid="provider-account-info-unsupported">
          Refresh is not available: {support.reason || 'this Dispatcharr does not support it.'}
        </p>
      )}
      {data && accounts.length === 0 && (
        <div className="empty-state" role="status">No Xtream Codes M3U accounts.</div>
      )}
      {accounts.length > 0 && (
        <table className="chart-data-table">
          <caption>Provider account info by M3U profile</caption>
          <thead>
            <tr>
              <th scope="col">Account / profile</th>
              <th scope="col">Status</th>
              <th scope="col">Expires</th>
              <th scope="col">Connections (active / max)</th>
              <th scope="col">Last refreshed</th>
              <th scope="col"><span className="visually-hidden">Refresh</span></th>
            </tr>
          </thead>
          <tbody>
            {accounts.flatMap((account) =>
              account.profiles.map((profile) => {
                const key = profileKey(account.account_id, profile.profile_id);
                const state = refreshing[key];
                const warn = profile.expiry === 'soon' || profile.expiry === 'expired';
                return (
                  <tr key={key} data-testid={`provider-account-info-${key}`}>
                    <td>
                      {account.account_name || `Account ${account.account_id}`}
                      {' / '}
                      {profile.profile_name || `Profile ${profile.profile_id}`}
                    </td>
                    <td>
                      {profile.provider_status || 'Unknown'}
                      {profile.is_trial ? ' (trial)' : ''}
                    </td>
                    <td
                      className={warn ? 'provider-account-expiry-warning' : undefined}
                      role={warn ? 'alert' : undefined}
                    >
                      {warn && (
                        <span className="material-icons provider-account-warning-icon" aria-hidden="true">
                          warning
                        </span>
                      )}
                      {expiryText(profile, warningDays)}
                    </td>
                    <td>
                      {formatCount(profile.active_connections)} / {formatCount(profile.max_connections)}
                    </td>
                    <td>{formatWhen(profile.refreshed_at)}</td>
                    <td>
                      <button
                        type="button"
                        className="chart-data-toggle"
                        disabled={!support?.supported || state === 'pending'}
                        onClick={() => void refresh(account.account_id, profile.profile_id)}
                        aria-label={`Refresh account info for ${account.account_name || `account ${account.account_id}`}, profile ${profile.profile_name || profile.profile_id}`}
                      >
                        Refresh
                      </button>
                      <span className="provider-account-refresh-status" role="status" aria-live="polite">
                        {state === 'failed' ? refreshErrors[key] : refreshStatusText(state)}
                      </span>
                    </td>
                  </tr>
                );
              }),
            )}
          </tbody>
        </table>
      )}
    </div>
  );
}

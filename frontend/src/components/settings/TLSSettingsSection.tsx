/**
 * TLSSettingsSection Component
 *
 * Admin panel for configuring TLS/SSL certificates with Let's Encrypt
 * or manual certificate upload.
 */
import { logger } from '../../utils/logger';
import { useState, useEffect, useCallback, useRef } from 'react';
import * as api from '../../services/api';
import type { TLSStatus } from '../../types';
import { useNotifications } from '../../contexts/NotificationContext';
import { TypeToConfirmDialog } from '../TypeToConfirmDialog';
import './TLSSettingsSection.css';

/**
 * Typed confirmation for deleting the certificate when the stored status names
 * no domain (a manual upload saved without one). When a domain is known the
 * operator types that instead, so the confirmation names what is destroyed.
 */
const DELETE_CERTIFICATE_FALLBACK_CONFIRMATION = 'DELETE CERTIFICATE';

interface Props {
  isAdmin: boolean;
}

export function TLSSettingsSection({ isAdmin }: Props) {
  const notifications = useNotifications();
  const [status, setStatus] = useState<TLSStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [requesting, setRequesting] = useState(false);
  const [dnsChallenge, setDnsChallenge] = useState<string | null>(null);
  const [confirmDeleteCertificate, setConfirmDeleteCertificate] = useState(false);

  // Form state
  const [enabled, setEnabled] = useState(false);
  const [mode, setMode] = useState<'letsencrypt' | 'manual'>('letsencrypt');
  const [domain, setDomain] = useState('');
  const [httpsPort, setHttpsPort] = useState(6143);
  const [acmeEmail, setAcmeEmail] = useState('');
  const [useStaging, setUseStaging] = useState(false);
  const [dnsProvider, setDnsProvider] = useState('');
  const [dnsApiToken, setDnsApiToken] = useState('');
  const [dnsZoneId, setDnsZoneId] = useState('');
  // AWS Route53 credentials
  const [awsAccessKeyId, setAwsAccessKeyId] = useState('');
  const [awsSecretAccessKey, setAwsSecretAccessKey] = useState('');
  const [awsRegion, setAwsRegion] = useState('us-east-1');
  const [autoRenew, setAutoRenew] = useState(true);
  const [renewDaysBefore, setRenewDaysBefore] = useState(30);
  const [allowHttpSessionCookies, setAllowHttpSessionCookies] = useState(false);

  // File upload refs
  const certFileRef = useRef<HTMLInputElement>(null);
  const keyFileRef = useRef<HTMLInputElement>(null);
  const chainFileRef = useRef<HTMLInputElement>(null);

  // Load status on mount
  useEffect(() => {
    if (!isAdmin) return;

    const loadData = async () => {
      try {
        setLoading(true);
        const [statusData, settingsData] = await Promise.all([
          api.getTLSStatus(),
          api.getTLSSettings(),
        ]);

        setStatus(statusData);

        // Populate form
        setEnabled(settingsData.enabled);
        setMode(settingsData.mode);
        setDomain(settingsData.domain);
        setHttpsPort(settingsData.https_port || 6143);
        setAcmeEmail(settingsData.acme_email);
        setUseStaging(settingsData.use_staging);
        setDnsProvider(settingsData.dns_provider);
        setDnsZoneId(settingsData.dns_zone_id);
        // AWS Route53 credentials (may be masked)
        if (settingsData.aws_access_key_id) setAwsAccessKeyId(settingsData.aws_access_key_id);
        if (settingsData.aws_secret_access_key) setAwsSecretAccessKey(settingsData.aws_secret_access_key);
        if (settingsData.aws_region) setAwsRegion(settingsData.aws_region);
        setAutoRenew(settingsData.auto_renew);
        setRenewDaysBefore(settingsData.renew_days_before_expiry);
        setAllowHttpSessionCookies(settingsData.allow_http_session_cookies ?? false);
      } catch (err) {
        notifications.error('Failed to load TLS settings', 'TLS');
        logger.error('Failed to load TLS settings:', err);
      } finally {
        setLoading(false);
      }
    };

    loadData();
  }, [isAdmin, notifications]);

  const handleSave = useCallback(async () => {
    setSaving(true);
    setDnsChallenge(null);

    try {
      await api.configureTLS({
        enabled,
        mode,
        domain,
        https_port: httpsPort,
        acme_email: acmeEmail,
        use_staging: useStaging,
        dns_provider: dnsProvider,
        dns_api_token: dnsApiToken,
        dns_zone_id: dnsZoneId,
        aws_access_key_id: awsAccessKeyId,
        aws_secret_access_key: awsSecretAccessKey,
        aws_region: awsRegion,
        auto_renew: autoRenew,
        renew_days_before_expiry: renewDaysBefore,
        allow_http_session_cookies: allowHttpSessionCookies,
      });

      notifications.success('TLS settings saved');
      // Clear sensitive fields
      setDnsApiToken('');
      setAwsAccessKeyId('');
      setAwsSecretAccessKey('');

      // Refresh status
      const newStatus = await api.getTLSStatus();
      setStatus(newStatus);
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to save settings';
      notifications.error(message);
    } finally {
      setSaving(false);
    }
  }, [
    enabled, mode, domain, httpsPort, acmeEmail, useStaging,
    dnsProvider, dnsApiToken, dnsZoneId, awsAccessKeyId, awsSecretAccessKey, awsRegion,
    autoRenew, renewDaysBefore, allowHttpSessionCookies, notifications,
  ]);

  const handleRequestCertificate = useCallback(async () => {
    setRequesting(true);
    setDnsChallenge(null);

    try {
      const result = await api.requestCertificate();

      if (result.success) {
        notifications.success(result.message);
        // Refresh status
        const newStatus = await api.getTLSStatus();
        setStatus(newStatus);
      } else {
        if (result.txt_record_name) {
          // Show DNS challenge info inline (needs to persist on screen)
          setDnsChallenge(
            `DNS-01 Challenge Required:\n` +
            `Create a TXT record:\n` +
            `Name: ${result.txt_record_name}\n` +
            `Value: ${result.txt_record_value}\n\n` +
            `After creating the record, click "Complete Challenge".`
          );
        } else {
          // Simple error - just toast, don't clutter the page
          notifications.error(result.message);
        }
      }
    } catch (err) {
      // API errors - just toast, don't clutter the page
      const message = err instanceof Error ? err.message : 'Certificate request failed';
      notifications.error(message);
    } finally {
      setRequesting(false);
    }
  }, [notifications]);

  const handleCompleteDNSChallenge = useCallback(async () => {
    setRequesting(true);
    setDnsChallenge(null);

    try {
      const result = await api.completeDNSChallenge();

      if (result.success) {
        notifications.success(result.message);
        setDnsChallenge(null);
        // Refresh status
        const newStatus = await api.getTLSStatus();
        setStatus(newStatus);
      } else {
        notifications.error(result.message);
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Challenge completion failed';
      notifications.error(message);
    } finally {
      setRequesting(false);
    }
  }, [notifications]);

  const handleUploadCertificate = useCallback(async () => {
    const certFile = certFileRef.current?.files?.[0];
    const keyFile = keyFileRef.current?.files?.[0];
    const chainFile = chainFileRef.current?.files?.[0];

    if (!certFile || !keyFile) {
      notifications.error('Please select both certificate and key files');
      return;
    }

    setRequesting(true);
    setDnsChallenge(null);

    try {
      const result = await api.uploadCertificate(certFile, keyFile, chainFile);

      if (result.success) {
        notifications.success(result.message);
        // Clear file inputs
        if (certFileRef.current) certFileRef.current.value = '';
        if (keyFileRef.current) keyFileRef.current.value = '';
        if (chainFileRef.current) chainFileRef.current.value = '';
        // Refresh status
        const newStatus = await api.getTLSStatus();
        setStatus(newStatus);
      } else {
        notifications.error(result.message);
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Certificate upload failed';
      notifications.error(message);
    } finally {
      setRequesting(false);
    }
  }, [notifications]);

  const handleRenewCertificate = useCallback(async () => {
    setRequesting(true);
    setDnsChallenge(null);

    try {
      const result = await api.renewCertificate();

      if (result.success) {
        notifications.success(result.message);
        // Refresh status
        const newStatus = await api.getTLSStatus();
        setStatus(newStatus);
      } else {
        notifications.error(result.message);
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Certificate renewal failed';
      notifications.error(message);
    } finally {
      setRequesting(false);
    }
  }, [notifications]);

  const handleDeleteCertificate = useCallback(async () => {
    setConfirmDeleteCertificate(false);
    setRequesting(true);
    setDnsChallenge(null);

    try {
      const result = await api.deleteCertificate();
      notifications.success(result.message);
      // Refresh status
      const newStatus = await api.getTLSStatus();
      setStatus(newStatus);
      setEnabled(false);
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to delete certificate';
      notifications.error(message);
    } finally {
      setRequesting(false);
    }
  }, [notifications]);

  const handleTestDNSProvider = useCallback(async () => {
    if (!dnsProvider) {
      notifications.error('Please select a DNS provider');
      return;
    }

    // Validate credentials based on provider
    if (dnsProvider === 'cloudflare' && !dnsApiToken) {
      notifications.error('Please enter Cloudflare API token');
      return;
    }
    if (dnsProvider === 'route53' && (!awsAccessKeyId || !awsSecretAccessKey)) {
      notifications.error('Please enter AWS Access Key ID and Secret Access Key');
      return;
    }

    try {
      const result = await api.testDNSProvider({
        provider: dnsProvider,
        api_token: dnsApiToken,
        zone_id: dnsZoneId,
        domain,
        aws_access_key_id: awsAccessKeyId,
        aws_secret_access_key: awsSecretAccessKey,
        aws_region: awsRegion,
      });

      if (result.success) {
        notifications.success(result.message);
        if (result.zone_id) {
          setDnsZoneId(result.zone_id);
        }
      } else {
        notifications.error(result.message);
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : 'DNS provider test failed';
      notifications.error(message);
    }
  }, [dnsProvider, dnsApiToken, dnsZoneId, domain, awsAccessKeyId, awsSecretAccessKey, awsRegion, notifications]);

  if (!isAdmin) {
    return (
      <div className="tls-settings-section">
        <p className="tls-settings-no-access">Admin access required to view TLS settings.</p>
      </div>
    );
  }

  if (loading) {
    return (
      <div className="tls-settings-section">
        <div className="loading-state">
          <span className="material-icons spinning">sync</span>
          Loading TLS settings...
        </div>
      </div>
    );
  }

  return (
    <div className="tls-settings-section">

      {dnsChallenge && (
        <div className="error-banner">
          <span className="material-icons">error</span>
          <pre className="tls-settings-error">{dnsChallenge}</pre>
        </div>
      )}

      {/* Break-glass banner (bead enhancedchannelmanager-04c0u.9).
          Both inputs to the escape hatch, because the checkbox below renders
          only the stored one — an operator who recovered with the environment
          variable and forgot the line saw an unchecked box and an "Encrypted"
          badge while every session cookie shipped without Secure. */}
      {status?.session_cookies_plaintext && (
        <div className="error-banner" role="alert">
          <span className="material-icons">warning</span>
          <div>
            <strong>Session cookies are being sent over plaintext HTTP.</strong>{' '}
            Emergency recovery is active
            {status.http_session_cookies_env_override && status.allow_http_session_cookies
              ? ' via both the ECM_ALLOW_HTTP_SESSION_COOKIES environment variable and the setting below'
              : status.http_session_cookies_env_override
                ? ' via the ECM_ALLOW_HTTP_SESSION_COOKIES environment variable on this container'
                : ' via the setting below'}
            . Anyone who can observe this network can steal a live session. Turn it
            off as soon as HTTPS is reachable
            {status.http_session_cookies_env_override
              ? '; the environment variable must be removed and ECM restarted.'
              : '.'}
          </div>
        </div>
      )}

      {/* Current Status */}
      {status && (
        <div className="tls-status-line">
          <span className="tls-status-label">Current Status:</span>
          <span className={`tls-status-badge ${status.enabled && status.has_certificate ? 'encrypted' : 'unencrypted'}`}>
            {status.enabled && status.has_certificate ? `Encrypted (port ${status.https_port})` : 'UNENCRYPTED'}
          </span>
          <span className="tls-status-fallback">
            {status.enabled && status.has_certificate
              ? 'HTTP remains available without authenticated sessions'
              : 'HTTP available'}
          </span>
        </div>
      )}

      {/* Configuration Form */}
      <div className="tls-config-card">
        <h3>
          <span className="material-icons">settings</span>
          Configuration
        </h3>

        <div className="tls-config-content">
          <div className="form-group-vertical">
            <label className="checkbox-label">
              <input
                type="checkbox"
                checked={enabled}
                onChange={(e) => setEnabled(e.target.checked)}
              />
              <span>Enable TLS/HTTPS</span>
            </label>
          </div>

          {enabled && (
          <>
            <div className="form-group-vertical">
              <label className="checkbox-label">
                <input
                  type="checkbox"
                  checked={allowHttpSessionCookies}
                  onChange={(e) => setAllowHttpSessionCookies(e.target.checked)}
                />
                <span>Emergency recovery: allow authenticated sessions over HTTP</span>
              </label>
              <span className="form-description">
                Break-glass only. This permits login and refresh cookies over plaintext HTTP,
                where another device on the network may steal them. Disable it immediately
                after recovering HTTPS access.
              </span>
            </div>
            <div className="form-group-vertical">
              <label>Certificate Mode</label>
              <div className="radio-group">
                <label className="radio-option">
                  <input
                    type="radio"
                    name="mode"
                    value="letsencrypt"
                    checked={mode === 'letsencrypt'}
                    onChange={() => setMode('letsencrypt')}
                  />
                  <span>Let's Encrypt (Automatic)</span>
                </label>
                <label className="radio-option">
                  <input
                    type="radio"
                    name="mode"
                    value="manual"
                    checked={mode === 'manual'}
                    onChange={() => setMode('manual')}
                  />
                  <span>Manual Certificate Upload</span>
                </label>
              </div>
            </div>

            {mode === 'letsencrypt' && (
              <>
                <div className="form-group-vertical">
                  <label htmlFor="domain">Domain Name</label>
                  <span className="form-description">The domain where ECM will be accessible (must point to this server)</span>
                  <input
                    type="text"
                    id="domain"
                    value={domain}
                    onChange={(e) => setDomain(e.target.value)}
                    placeholder="ecm.example.com"
                  />
                </div>

                <div className="form-group-vertical">
                  <label htmlFor="httpsPort">HTTPS Port</label>
                  <span className="form-description">HTTPS will listen on this port (default: 6143). HTTP stays on its configured port for health checks and emergency recovery, but does not receive authenticated browser cookies by default.</span>
                  <input
                    type="number"
                    id="httpsPort"
                    value={httpsPort}
                    onChange={(e) => setHttpsPort(parseInt(e.target.value) || 6143)}
                    min={1}
                    max={65535}
                  />
                </div>

                <div className="form-group-vertical">
                  <label htmlFor="acmeEmail">Email Address</label>
                  <span className="form-description">Contact email for Let's Encrypt account (renewal notifications)</span>
                  <input
                    type="email"
                    id="acmeEmail"
                    value={acmeEmail}
                    onChange={(e) => setAcmeEmail(e.target.value)}
                    placeholder="admin@example.com"
                  />
                </div>

                <div className="form-group-vertical">
                  <label htmlFor="dnsProvider">DNS Provider (for automatic TXT record management)</label>
                  <span className="form-description">
                    Select Cloudflare or Route53 for automatic DNS record creation.
                    For other providers, select "Manual" and create the TXT record yourself when prompted.
                  </span>
                  <select
                    id="dnsProvider"
                    value={dnsProvider}
                    onChange={(e) => setDnsProvider(e.target.value)}
                  >
                    <option value="">Manual / Other Provider</option>
                    <option value="cloudflare">Cloudflare (automatic)</option>
                    <option value="route53">AWS Route53 (automatic)</option>
                  </select>
                </div>

                {dnsProvider === 'cloudflare' && (
                  <div className="form-group-vertical">
                    <label htmlFor="dnsApiToken">Cloudflare API Token</label>
                    <span className="form-description">API token with DNS:Edit permission for your zone</span>
                    <input
                      type="password"
                      id="dnsApiToken"
                      value={dnsApiToken}
                      onChange={(e) => setDnsApiToken(e.target.value)}
                      placeholder="Enter Cloudflare API token..."
                    />
                  </div>
                )}

                {dnsProvider === 'route53' && (
                  <>
                    <div className="form-group-vertical">
                      <label htmlFor="awsAccessKeyId">AWS Access Key ID</label>
                      <span className="form-description">IAM user access key with Route53 permissions</span>
                      <input
                        type="text"
                        id="awsAccessKeyId"
                        value={awsAccessKeyId}
                        onChange={(e) => setAwsAccessKeyId(e.target.value)}
                        placeholder="AKIA..."
                      />
                    </div>

                    <div className="form-group-vertical">
                      <label htmlFor="awsSecretAccessKey">AWS Secret Access Key</label>
                      <input
                        type="password"
                        id="awsSecretAccessKey"
                        value={awsSecretAccessKey}
                        onChange={(e) => setAwsSecretAccessKey(e.target.value)}
                        placeholder="Enter secret access key..."
                      />
                    </div>

                    <div className="form-group-vertical">
                      <label htmlFor="awsRegion">AWS Region</label>
                      <span className="form-description">Route53 is global, but SDK requires a region</span>
                      <select
                        id="awsRegion"
                        value={awsRegion}
                        onChange={(e) => setAwsRegion(e.target.value)}
                      >
                        <option value="us-east-1">US East (N. Virginia)</option>
                        <option value="us-east-2">US East (Ohio)</option>
                        <option value="us-west-1">US West (N. California)</option>
                        <option value="us-west-2">US West (Oregon)</option>
                        <option value="eu-west-1">EU (Ireland)</option>
                        <option value="eu-west-2">EU (London)</option>
                        <option value="eu-central-1">EU (Frankfurt)</option>
                        <option value="ap-northeast-1">Asia Pacific (Tokyo)</option>
                        <option value="ap-southeast-1">Asia Pacific (Singapore)</option>
                        <option value="ap-southeast-2">Asia Pacific (Sydney)</option>
                      </select>
                    </div>
                  </>
                )}

                <div className="form-group-vertical">
                  <label htmlFor="dnsZoneId">Zone/Hosted Zone ID (Optional)</label>
                  <span className="form-description">Leave empty to auto-detect from domain</span>
                  <input
                    type="text"
                    id="dnsZoneId"
                    value={dnsZoneId}
                    onChange={(e) => setDnsZoneId(e.target.value)}
                    placeholder="Auto-detected from domain"
                  />
                </div>

                <button
                  type="button"
                  className="btn-secondary"
                  onClick={handleTestDNSProvider}
                  disabled={!dnsProvider}
                >
                  Test DNS Provider
                </button>

                <div className="form-group-vertical">
                  <label className="checkbox-label">
                    <input
                      type="checkbox"
                      checked={useStaging}
                      onChange={(e) => setUseStaging(e.target.checked)}
                    />
                    <span>Use Staging Environment (for testing)</span>
                  </label>
                  <span className="form-description">Uses Let's Encrypt staging server (certificates won't be trusted)</span>
                </div>

                <div className="form-group-vertical">
                  <label className="checkbox-label">
                    <input
                      type="checkbox"
                      checked={autoRenew}
                      onChange={(e) => setAutoRenew(e.target.checked)}
                    />
                    <span>Auto-Renew Certificate</span>
                  </label>
                </div>

                {autoRenew && (
                  <div className="form-group-vertical">
                    <label htmlFor="renewDaysBefore">Renew Days Before Expiry</label>
                    <input
                      type="number"
                      id="renewDaysBefore"
                      value={renewDaysBefore}
                      onChange={(e) => setRenewDaysBefore(parseInt(e.target.value) || 30)}
                      min={1}
                      max={60}
                    />
                  </div>
                )}
              </>
            )}

            {mode === 'manual' && (
              <div className="manual-upload-section">
                <div className="form-group-vertical">
                  <label htmlFor="certFile">Certificate File (PEM)</label>
                  <input
                    type="file"
                    id="certFile"
                    ref={certFileRef}
                    accept=".pem,.crt,.cer"
                  />
                </div>

                <div className="form-group-vertical">
                  <label htmlFor="keyFile">Private Key File (PEM)</label>
                  <input
                    type="file"
                    id="keyFile"
                    ref={keyFileRef}
                    accept=".pem,.key"
                  />
                </div>

                <div className="form-group-vertical">
                  <label htmlFor="chainFile">Chain File (Optional)</label>
                  <span className="form-description">Intermediate certificates (if not included in certificate file)</span>
                  <input
                    type="file"
                    id="chainFile"
                    ref={chainFileRef}
                    accept=".pem,.crt"
                  />
                </div>

                <button
                  type="button"
                  className="btn-primary"
                  onClick={handleUploadCertificate}
                  disabled={requesting}
                >
                  {requesting ? 'Uploading...' : 'Upload Certificate'}
                </button>
              </div>
            )}
          </>
        )}
        </div>
      </div>

      {/* Actions */}
      <div className="tls-actions">
        <button
          type="button"
          className="btn-primary"
          onClick={handleSave}
          disabled={saving}
        >
          {saving ? 'Saving...' : '1. Save Settings'}
        </button>

        {enabled && mode === 'letsencrypt' && (
          <>
            <button
              type="button"
              className="btn-secondary"
              onClick={handleRequestCertificate}
              disabled={requesting || !domain || !acmeEmail}
            >
              {requesting ? 'Requesting...' : '2. Request Certificate'}
            </button>

            {/* Only show Complete DNS Challenge for manual DNS setup (no provider configured) */}
            {!dnsProvider && (
              <button
                type="button"
                className="btn-secondary"
                onClick={handleCompleteDNSChallenge}
                disabled={requesting}
              >
                3. Complete DNS Challenge
              </button>
            )}
          </>
        )}

        {status?.has_certificate && (
          <>
            {status.mode === 'letsencrypt' && (
              <button
                type="button"
                className="btn-secondary"
                onClick={handleRenewCertificate}
                disabled={requesting}
              >
                {requesting ? 'Renewing...' : 'Renew Certificate'}
              </button>
            )}

            <button
              type="button"
              className="btn-danger"
              onClick={() => setConfirmDeleteCertificate(true)}
              disabled={requesting}
            >
              Delete Certificate
            </button>
          </>
        )}
      </div>

      {/* Info Box */}
      <div className="tls-info-box">
        <h4>
          <span className="material-icons">help_outline</span>
          About TLS Certificates
        </h4>
        <ul>
          <li>
            <strong>Dual-Port Setup:</strong> HTTP continues listening on its configured port (default 6100),
            but authenticated browser sessions are restricted to HTTPS after TLS is enabled.
            HTTPS runs on the configured port (default 6143).
          </li>
          <li>
            <strong>Let's Encrypt</strong> provides free, automated certificates valid for 90 days.
            Auto-renewal will request a new certificate before expiry.
          </li>
          <li>
            <strong>DNS-01 Challenge</strong> validates domain ownership via DNS TXT record.
            Requires API access to Cloudflare or AWS Route53. Works behind firewalls and NAT.
          </li>
          <li>
            <strong>Manual Upload</strong> allows using certificates from any Certificate Authority.
            You are responsible for renewal.
          </li>
          <li>
            After enabling TLS, ECM will restart. Use HTTPS on port {httpsPort}. Plain HTTP
            remains useful for health checks; browser login over HTTP requires the explicitly
            insecure emergency-recovery option above.
          </li>
        </ul>
      </div>

      {confirmDeleteCertificate && (
        <TypeToConfirmDialog
          title="Delete TLS Certificate"
          message={
            <>
              This deletes the certificate and private key
              {status?.domain ? <> for <strong>{status.domain}</strong></> : null}, stops the
              HTTPS listener and turns TLS off. There is no undo: to serve HTTPS again you must
              request a new certificate or upload one.
            </>
          }
          confirmText={status?.domain?.trim() || DELETE_CERTIFICATE_FALLBACK_CONFIRMATION}
          confirmLabel="Delete certificate"
          busy={requesting}
          onCancel={() => setConfirmDeleteCertificate(false)}
          onConfirm={handleDeleteCertificate}
        />
      )}
    </div>
  );
}

export default TLSSettingsSection;

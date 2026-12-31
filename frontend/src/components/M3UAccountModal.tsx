import { logger } from '../utils/logger';
import { useState, useEffect, memo, useRef } from 'react';
import type { M3UAccount, M3UAccountType, M3UAccountCreateRequest, ServerGroup } from '../types';
import * as api from '../services/api';
import { useAsyncOperation } from '../hooks/useAsyncOperation';
import { ModalOverlay } from './ModalOverlay';
import { useOwnedDialog } from '../hooks/useOwnedDialog';
import { isHDHomerunLineupUrl } from '../utils/hdhomerun';
import { syncTargetBaseUrlChanged } from '../utils/outboundBaseUrl';
import './ModalBase.css';
import './M3UAccountModal.css';

// What the backend shows in place of a credential in a URL (obfuscate.REDACTED).
const REDACTION_MASK = '***REDACTED***';

// The stream identity fields Dispatcharr knows, in display order (bead p85z2).
const HASH_KEY_FIELD_LABELS: Record<string, string> = {
  name: 'Name',
  url: 'URL',
  tvg_id: 'TVG ID',
  m3u_id: 'M3U account (keeps streams distinct from other accounts)',
  group: 'Group',
};
const HASH_KEY_FIELDS = Object.keys(HASH_KEY_FIELD_LABELS);

/** The known fields a stored hash key names, in display order. */
function hashKeyFields(raw: string | null | undefined): string[] {
  const named = new Set((raw ?? '').split(',').map((f) => f.trim()).filter(Boolean));
  return HASH_KEY_FIELDS.filter((f) => named.has(f));
}

/** Whether two hash keys name the same field set (order does not matter to Dispatcharr). */
function sameHashKey(a: string | null, b: string | null | undefined): boolean {
  const left = hashKeyFields(a);
  const right = hashKeyFields(b);
  return left.length === right.length && left.every((f, i) => f === right[i]);
}

// UI-only account type that includes HDHR (which gets converted to STD for API)
type UIAccountType = M3UAccountType | 'HDHR';

// Helper to extract IP/host from HD Homerun URL
function extractHDHomerunIP(url: string): string {
  if (!url) return '';
  try {
    const parsed = new URL(url);
    return parsed.host; // Returns host:port or just host
  } catch {
    return '';
  }
}

interface M3UAccountModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSaved: () => void;
  account: M3UAccount | null; // null = creating new
  serverGroups: ServerGroup[];
}

export const M3UAccountModal = memo(function M3UAccountModal({
  isOpen,
  onClose,
  onSaved,
  account,
  serverGroups,
}: M3UAccountModalProps) {
  const { titleId, containerRef } = useOwnedDialog(isOpen);
  const isEdit = account !== null;

  // The account holds no provider password (bead
  // enhancedchannelmanager-tsbdq). "Leave blank to keep" is the right hint
  // only when there IS a stored value; after restoring a standard (redacted)
  // artifact there is not, and following that hint guarantees the account
  // keeps failing to authenticate. The read never returns the password (bead
  // nqob0); `password_configured` says whether one is stored, and the backend
  // counts the redaction placeholder as not stored.
  const storedPasswordMissing = isEdit && !account.password_configured;

  // Form state
  const [name, setName] = useState('');
  const [accountType, setAccountType] = useState<UIAccountType>('STD');
  const [serverUrl, setServerUrl] = useState('');
  const [hdhrIP, setHdhrIP] = useState(''); // HD Homerun IP address
  const [filePath, setFilePath] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [serverGroup, setServerGroup] = useState<number | null>(null);
  const [maxStreams, setMaxStreams] = useState(0);
  const [refreshInterval, setRefreshInterval] = useState(24);
  const [staleStreamDays, setStaleStreamDays] = useState(7);
  const [enableVod, setEnableVod] = useState(false);
  const [autoEnableLive, setAutoEnableLive] = useState(true);
  const [autoEnableVod, setAutoEnableVod] = useState(false);
  const [autoEnableSeries, setAutoEnableSeries] = useState(false);
  const [isActive, setIsActive] = useState(true);

  // Stream identity fields (bead p85z2). null options = not read (yet or at all).
  const [hashKeyOptions, setHashKeyOptions] = useState<api.M3UAccountOptions['hash_key'] | null>(null);
  const [hashKeyOptionsFailed, setHashKeyOptionsFailed] = useState(false);
  const [useGlobalHashKey, setUseGlobalHashKey] = useState(true);
  const [hashKeySelection, setHashKeySelection] = useState<string[]>([]);
  // Set when a save would change an existing account's fields: the modal then
  // asks for confirmation, stating the rehash and its effect, before saving.
  const [confirmingRehash, setConfirmingRehash] = useState(false);

  // File upload state
  const [uploadedFileName, setUploadedFileName] = useState('');
  const [uploading, setUploading] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // Server group dropdown state
  const [serverGroupDropdownOpen, setServerGroupDropdownOpen] = useState(false);
  const serverGroupDropdownRef = useRef<HTMLDivElement>(null);

  // UI state
  const { loading, error, execute, setError, clearError } = useAsyncOperation();

  // Reset form when modal opens/closes or account changes
  useEffect(() => {
    if (isOpen) {
      if (account) {
        // Editing existing account
        setName(account.name);
        setFilePath(account.file_path || '');
        setUploadedFileName('');
        setUsername(account.username || '');
        setPassword(''); // Never pre-fill password
        setServerGroup(account.server_group);
        setMaxStreams(account.max_streams);
        setRefreshInterval(account.refresh_interval);
        setStaleStreamDays(account.stale_stream_days);
        setEnableVod(account.enable_vod);
        setAutoEnableLive(account.auto_enable_new_groups_live);
        setAutoEnableVod(account.auto_enable_new_groups_vod);
        setAutoEnableSeries(account.auto_enable_new_groups_series);
        setIsActive(account.is_active);
        setUseGlobalHashKey(!account.hash_key);
        setHashKeySelection(hashKeyFields(account.hash_key));

        // Detect if this is an HD Homerun account (STD with lineup.m3u URL).
        // Deliberately the narrow lineup test, not `isHDHomerunUrl` — HD
        // Homerun mode rewrites the URL on save, so anything it opens must be
        // a URL it can reconstruct from the host alone (bead
        // enhancedchannelmanager-sccol).
        if (account.account_type === 'STD' && isHDHomerunLineupUrl(account.server_url)) {
          setAccountType('HDHR');
          setHdhrIP(extractHDHomerunIP(account.server_url || ''));
          setServerUrl('');
        } else {
          setAccountType(account.account_type);
          setServerUrl(account.server_url || '');
          setHdhrIP('');
        }
      } else {
        // Creating new account - reset to defaults
        setName('');
        setAccountType('STD');
        setServerUrl('');
        setHdhrIP('');
        setFilePath('');
        setUploadedFileName('');
        setUsername('');
        setPassword('');
        setServerGroup(null);
        setMaxStreams(0);
        setRefreshInterval(24);
        setStaleStreamDays(7);
        setEnableVod(false);
        setAutoEnableLive(true);
        setAutoEnableVod(false);
        setAutoEnableSeries(false);
        setIsActive(true);
        setUseGlobalHashKey(true);
        setHashKeySelection([]);
      }
      setConfirmingRehash(false);
      clearError();
      setServerGroupDropdownOpen(false);
    }
  }, [isOpen, account, clearError]);

  // What this Dispatcharr supports for stream identity fields (bead p85z2).
  // Read once per open; a failure leaves the control disabled with the reason.
  useEffect(() => {
    if (!isOpen) return;
    let cancelled = false;
    setHashKeyOptionsFailed(false);
    (async () => {
      try {
        const options = await api.getM3UAccountOptions();
        if (!cancelled) setHashKeyOptions(options?.hash_key ?? null);
        if (!cancelled && !options?.hash_key) setHashKeyOptionsFailed(true);
      } catch (err) {
        logger.warn('Could not read M3U account options:', err);
        if (!cancelled) {
          setHashKeyOptions(null);
          setHashKeyOptionsFailed(true);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [isOpen]);

  const hashKeySupported = hashKeyOptions?.supported === true;
  const hashKeyDisabledReason = hashKeyOptionsFailed
    ? 'ECM could not read whether this Dispatcharr supports it, so it cannot be changed here now.'
    : hashKeyOptions && !hashKeyOptions.supported
      ? hashKeyOptions.reason || 'This Dispatcharr does not support it.'
      : null;
  const wantedHashKey = useGlobalHashKey ? null : hashKeySelection.join(',');
  const hashKeyChanged = isEdit && hashKeySupported && !sameHashKey(wantedHashKey, account?.hash_key);

  const toggleHashKeyField = (field: string, checked: boolean) => {
    setConfirmingRehash(false);
    setHashKeySelection((current) =>
      HASH_KEY_FIELDS.filter((f) => (f === field ? checked : current.includes(f))),
    );
  };

  // Close server group dropdown on outside click
  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (serverGroupDropdownRef.current && !serverGroupDropdownRef.current.contains(event.target as Node)) {
        setServerGroupDropdownOpen(false);
      }
    };

    if (serverGroupDropdownOpen) {
      document.addEventListener('mousedown', handleClickOutside);
      return () => document.removeEventListener('mousedown', handleClickOutside);
    }
  }, [serverGroupDropdownOpen]);

  // Bead ekmum: Dispatcharr sends an XtreamCodes account's stored password to
  // its server URL on every refresh, so the backend refuses a new server URL,
  // or a switch to XtreamCodes, unless the password is sent with it. The URL is
  // compared as the backend compares it (path included; a trailing slash and
  // the case of the scheme and host are not a change).
  const xcPasswordRequired = isEdit && accountType === 'XC' && !storedPasswordMissing
    && !password.trim()
    && (account.account_type !== 'XC'
      || syncTargetBaseUrlChanged(serverUrl.trim(), account.server_url || ''));

  // Bead 5ke10: the read shows the server URL with its credentials masked.
  // Sent back exactly as shown, it keeps the stored URL; edited with the mask
  // still in it, the backend refuses it, so the form warns first.
  const shownUrlUnchanged = isEdit && serverUrl.trim() === (account.server_url || '');
  const serverUrlHint = isEdit && account.server_url_redacted && shownUrlUnchanged ? (
    <span className="form-hint">
      Credentials in this URL are hidden. Leave it as it is to keep them, or enter the
      whole URL to change it.
    </span>
  ) : !shownUrlUnchanged && serverUrl.includes(REDACTION_MASK) ? (
    <span className="form-hint form-hint-warning" role="alert">
      The URL still holds {REDACTION_MASK} in place of a credential. Enter the whole URL
      with the real values, or put it back as it was to keep the stored one.
    </span>
  ) : null;

  const handleSave = async () => {
    // Validation
    if (!name.trim()) {
      setError('Name is required');
      return;
    }

    if (accountType === 'STD') {
      if (!serverUrl.trim() && !filePath.trim()) {
        setError('Either M3U URL or file path is required');
        return;
      }
    } else if (accountType === 'HDHR') {
      if (!hdhrIP.trim()) {
        setError('HD Homerun IP address is required');
        return;
      }
    } else {
      // XtreamCodes
      if (!serverUrl.trim()) {
        setError('Server URL is required for XtreamCodes accounts');
        return;
      }
      if (isEdit) {
        // When editing, only require username (pre-filled from account).
        // Password is optional — only needed if changing credentials.
        if (!username.trim()) {
          setError('Username is required for XtreamCodes accounts');
          return;
        }
        if (xcPasswordRequired) {
          setError('Password is required when changing the server URL or switching to XtreamCodes');
          return;
        }
      } else {
        // New account: both required
        if (!username.trim() || !password.trim()) {
          setError('Username and password are required for XtreamCodes accounts');
          return;
        }
      }
    }

    if (hashKeySupported && !useGlobalHashKey && hashKeySelection.length === 0) {
      setError("Choose at least one field that identifies streams, or use Dispatcharr's global default.");
      return;
    }

    // Changing an existing account's fields rehashes its streams: ask first.
    if (hashKeyChanged && !confirmingRehash) {
      clearError();
      setConfirmingRehash(true);
      return;
    }

    await execute(async () => {
      // Convert HDHR to STD with constructed URL
      const apiAccountType: M3UAccountType = accountType === 'HDHR' ? 'STD' : accountType;
      const apiServerUrl = accountType === 'HDHR'
        ? `http://${hdhrIP.trim()}/lineup.m3u`
        : (serverUrl.trim() || null);

      // For XC edits, only include username/password if they were actually changed
      const usernameChanged = !isEdit || username.trim() !== (account?.username || '');
      const passwordChanged = password.trim() !== '';

      const data: Record<string, unknown> = {
        name: name.trim(),
        account_type: apiAccountType,
        server_url: apiServerUrl,
        file_path: accountType === 'STD' ? (filePath.trim() || null) : null,
        server_group: serverGroup,
        max_streams: maxStreams,
        refresh_interval: refreshInterval,
        stale_stream_days: staleStreamDays,
        enable_vod: enableVod,
        auto_enable_new_groups_live: autoEnableLive,
        auto_enable_new_groups_vod: autoEnableVod,
        auto_enable_new_groups_series: autoEnableSeries,
        is_active: isActive,
      };

      if (accountType === 'XC') {
        if (usernameChanged) data.username = username.trim() || null;
        if (passwordChanged) data.password = password.trim() || null;
      }

      // Sent only when it changes something: on edit a changed field set
      // (confirmed above), on create a choice other than the global default.
      if (hashKeySupported && (isEdit ? hashKeyChanged : wantedHashKey !== null)) {
        data.hash_key = wantedHashKey;
      }

      if (isEdit) {
        await api.updateM3UAccount(account!.id, data);
      } else {
        // Create account and immediately trigger refresh to avoid "Pending Setup" state
        const newAccount = await api.createM3UAccount(data as unknown as M3UAccountCreateRequest);
        try {
          await api.refreshM3UAccount(newAccount.id);
          // Wait for Dispatcharr to update state before reloading data in ECM
          await new Promise(resolve => setTimeout(resolve, 2500));
        } catch (refreshErr) {
          // Don't fail the whole operation if refresh fails - account was created successfully
          logger.warn('Auto-refresh failed after account creation:', refreshErr);
        }
      }

      onSaved();
      onClose();
    });
  };

  const handleFileUpload = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;

    // Validate file type
    if (!file.name.toLowerCase().endsWith('.m3u') && !file.name.toLowerCase().endsWith('.m3u8')) {
      setError('Invalid file type. Only .m3u and .m3u8 files are allowed.');
      return;
    }

    setUploading(true);
    clearError();

    try {
      const result = await api.uploadM3UFile(file);
      setFilePath(result.file_path);
      setUploadedFileName(result.original_name);
      // Clear the URL field since we're using a file
      setServerUrl('');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to upload file');
    } finally {
      setUploading(false);
      // Reset the input so the same file can be selected again
      if (fileInputRef.current) {
        fileInputRef.current.value = '';
      }
    }
  };

  if (!isOpen) return null;

  return (
    <ModalOverlay onClose={onClose} role="dialog" aria-modal="true" aria-labelledby={titleId}>
      <div className="modal-container m3u-account-modal" ref={containerRef}>
        <div className="modal-header">
          <h2 id={titleId}>{isEdit ? 'Edit M3U Account' : 'Add M3U Account'}</h2>
          <button className="modal-close-btn" onClick={onClose} aria-label="Close" title="Close">
            <span className="material-icons" aria-hidden="true">close</span>
          </button>
        </div>

        <div className="modal-body">
          {/* Account Name */}
          <div className="modal-form-group">
            <label htmlFor="name">Account Name</label>
            <input
              id="name"
              type="text"
              placeholder="My IPTV Provider"
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </div>

          {/* Account Type */}
          <div className="modal-form-group">
            <label>Account Type</label>
            <div className="radio-group">
              <label className="radio-label">
                <input
                  type="radio"
                  name="accountType"
                  checked={accountType === 'STD'}
                  onChange={() => setAccountType('STD')}
                />
                <span>Standard M3U</span>
              </label>
              <label className="radio-label">
                <input
                  type="radio"
                  name="accountType"
                  checked={accountType === 'XC'}
                  onChange={() => setAccountType('XC')}
                />
                <span>XtreamCodes</span>
              </label>
              <label className="radio-label">
                <input
                  type="radio"
                  name="accountType"
                  checked={accountType === 'HDHR'}
                  onChange={() => setAccountType('HDHR')}
                />
                <span>HD Homerun</span>
              </label>
            </div>
          </div>

          {/* Standard M3U Fields */}
          {accountType === 'STD' && (
            <>
              <div className="modal-form-group">
                <label htmlFor="serverUrl">M3U URL</label>
                <input
                  id="serverUrl"
                  type="text"
                  placeholder="http://provider.com/get.php?..."
                  value={serverUrl}
                  onChange={(e) => setServerUrl(e.target.value)}
                />
                {serverUrlHint}
              </div>
              <div className="form-or">- or -</div>
              <div className="modal-form-group">
                <label>Upload M3U File</label>
                <div className="file-upload-row">
                  <input
                    ref={fileInputRef}
                    type="file"
                    accept=".m3u,.m3u8"
                    onChange={handleFileUpload}
                    style={{ display: 'none' }}
                  />
                  <button
                    type="button"
                    className="modal-btn modal-btn-secondary"
                    onClick={() => fileInputRef.current?.click()}
                    disabled={uploading}
                  >
                    {uploading ? 'Uploading...' : 'Choose File'}
                  </button>
                  {uploadedFileName && (
                    <span className="uploaded-file-name">{uploadedFileName}</span>
                  )}
                </div>
              </div>
              <div className="form-or">- or -</div>
              <div className="modal-form-group">
                <label htmlFor="filePath">Server File Path</label>
                <input
                  id="filePath"
                  type="text"
                  placeholder="/path/to/playlist.m3u"
                  value={filePath}
                  onChange={(e) => {
                    setFilePath(e.target.value);
                    setUploadedFileName(''); // Clear uploaded file name when typing
                  }}
                />
                <span className="form-hint">Path to M3U file on the server</span>
              </div>
            </>
          )}

          {/* XtreamCodes Fields */}
          {accountType === 'XC' && (
            <>
              <div className="modal-form-group">
                <label htmlFor="xcServerUrl">Server URL</label>
                <input
                  id="xcServerUrl"
                  type="text"
                  placeholder="http://xtream.provider.com:8080"
                  value={serverUrl}
                  onChange={(e) => setServerUrl(e.target.value)}
                />
                {serverUrlHint}
              </div>
              <div className="modal-form-group">
                <label htmlFor="xcUsername">Username</label>
                <input
                  id="xcUsername"
                  type="text"
                  placeholder="username"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                />
              </div>
              <div className="modal-form-group">
                <label htmlFor="xcPassword">Password</label>
                <input
                  id="xcPassword"
                  type="password"
                  placeholder={storedPasswordMissing
                    ? 'No stored password — enter it'
                    : isEdit ? 'Password stored; leave blank to keep' : 'password'}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                />
                {storedPasswordMissing ? (
                  <span className="form-hint form-hint-warning" role="alert">
                    This account has no stored password and must be re-entered before it can
                    authenticate. A standard (redacted) backup does not carry provider
                    credentials, so a restore leaves this field empty on purpose.
                  </span>
                ) : xcPasswordRequired ? (
                  <span className="form-hint form-hint-warning" role="alert" data-testid="m3u-password-required-hint">
                    {account?.account_type === 'XC' ? 'The server URL changed' : 'The account is now XtreamCodes'},
                    so enter the password again. ECM only lets the saved password go to the saved server.
                  </span>
                ) : isEdit ? (
                  <span className="form-hint">Only fill in if changing password, or the server URL</span>
                ) : null}
              </div>
            </>
          )}

          {/* HD Homerun Fields */}
          {accountType === 'HDHR' && (
            <div className="modal-form-group">
              <label htmlFor="hdhrIP">HD Homerun IP Address</label>
              <input
                id="hdhrIP"
                type="text"
                placeholder="192.168.1.100"
                value={hdhrIP}
                onChange={(e) => setHdhrIP(e.target.value)}
              />
              <span className="form-hint">URL will be: http://{hdhrIP || '<ip>'}/lineup.m3u</span>
            </div>
          )}

          <div className="form-group-divider" />

          {/* Common Settings */}
          <div className="modal-form-group">
            <label>Server Group</label>
            <div className="searchable-select-dropdown" ref={serverGroupDropdownRef}>
              <button
                type="button"
                className="dropdown-trigger"
                onClick={() => setServerGroupDropdownOpen(!serverGroupDropdownOpen)}
              >
                <span className="dropdown-value">
                  {serverGroup !== null
                    ? serverGroups.find(sg => sg.id === serverGroup)?.name || 'Unknown'
                    : 'None'}
                </span>
                <span className="material-icons">expand_more</span>
              </button>
              {serverGroupDropdownOpen && (
                <div className="dropdown-menu">
                  <div className="dropdown-options">
                    <div
                      className={`dropdown-option-item${serverGroup === null ? ' selected' : ''}`}
                      onClick={() => { setServerGroup(null); setServerGroupDropdownOpen(false); }}
                    >
                      None
                    </div>
                    {serverGroups.map((sg) => (
                      <div
                        key={sg.id}
                        className={`dropdown-option-item${serverGroup === sg.id ? ' selected' : ''}`}
                        onClick={() => { setServerGroup(sg.id); setServerGroupDropdownOpen(false); }}
                      >
                        {sg.name}
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>

          <div className="form-row">
            <div className="modal-form-group">
              <label htmlFor="maxStreams">Max Streams</label>
              <input
                id="maxStreams"
                type="number"
                min="0"
                placeholder="0 = unlimited"
                value={maxStreams}
                onChange={(e) => setMaxStreams(Number(e.target.value) || 0)}
              />
              <span className="form-hint">0 = unlimited</span>
            </div>
            <div className="modal-form-group">
              <label htmlFor="refreshInterval">Refresh (hours)</label>
              <input
                id="refreshInterval"
                type="number"
                min="0"
                value={refreshInterval}
                onChange={(e) => setRefreshInterval(Number(e.target.value))}
              />
              <span className="form-hint">0 = manual refresh only</span>
            </div>
            <div className="modal-form-group">
              <label htmlFor="staleDays">Stale Days</label>
              <input
                id="staleDays"
                type="number"
                min="0"
                value={staleStreamDays}
                onChange={(e) => setStaleStreamDays(Number(e.target.value) || 0)}
              />
            </div>
          </div>

          <div className="form-group-divider" />

          {/* Toggles */}
          <div className="modal-form-group">
            <label className="modal-checkbox-label">
              <input
                type="checkbox"
                checked={enableVod}
                onChange={(e) => setEnableVod(e.target.checked)}
              />
              <span>Enable VOD</span>
            </label>
          </div>

          <div className="modal-form-group">
            <label className="modal-checkbox-label">
              <input
                type="checkbox"
                checked={autoEnableLive}
                onChange={(e) => setAutoEnableLive(e.target.checked)}
              />
              <span>Auto-enable new groups (Live)</span>
            </label>
          </div>

          <div className="modal-form-group">
            <label className="modal-checkbox-label">
              <input
                type="checkbox"
                checked={autoEnableVod}
                onChange={(e) => setAutoEnableVod(e.target.checked)}
              />
              <span>Auto-enable new groups (VOD)</span>
            </label>
          </div>

          <div className="modal-form-group">
            <label className="modal-checkbox-label">
              <input
                type="checkbox"
                checked={autoEnableSeries}
                onChange={(e) => setAutoEnableSeries(e.target.checked)}
              />
              <span>Auto-enable new groups (Series)</span>
            </label>
          </div>

          <div className="modal-form-group">
            <label className="modal-checkbox-label">
              <input
                type="checkbox"
                checked={isActive}
                onChange={(e) => setIsActive(e.target.checked)}
              />
              <span>Active</span>
            </label>
          </div>

          <div className="form-group-divider" />

          {/* Advanced: stream identity fields (bead p85z2) */}
          <div className="modal-section" data-testid="m3u-hash-key-section">
            <div className="modal-section-title">Advanced</div>
            <div className="modal-form-group">
              <label id="m3u-hash-key-label">Fields that identify a stream</label>
              <div className="radio-group" role="radiogroup" aria-labelledby="m3u-hash-key-label">
                <label className="radio-label">
                  <input
                    type="radio"
                    name="hashKeyMode"
                    checked={useGlobalHashKey}
                    disabled={!hashKeySupported || loading}
                    onChange={() => {
                      setConfirmingRehash(false);
                      setUseGlobalHashKey(true);
                    }}
                  />
                  <span>
                    Use Dispatcharr&apos;s global default
                    {hashKeyOptions?.global_default ? ` (currently ${hashKeyOptions.global_default})` : ''}
                  </span>
                </label>
                <label className="radio-label">
                  <input
                    type="radio"
                    name="hashKeyMode"
                    checked={!useGlobalHashKey}
                    disabled={!hashKeySupported || loading}
                    onChange={() => {
                      setConfirmingRehash(false);
                      setUseGlobalHashKey(false);
                      if (hashKeySelection.length === 0) {
                        setHashKeySelection(hashKeyFields(hashKeyOptions?.global_default));
                      }
                    }}
                  />
                  <span>Choose fields for this account</span>
                </label>
              </div>
              {!useGlobalHashKey && (
                <div className="m3u-hash-key-fields">
                  {HASH_KEY_FIELDS.map((field) => (
                    <label key={field} className="modal-checkbox-label">
                      <input
                        type="checkbox"
                        checked={hashKeySelection.includes(field)}
                        disabled={!hashKeySupported || loading}
                        onChange={(e) => toggleHashKeyField(field, e.target.checked)}
                      />
                      <span>{HASH_KEY_FIELD_LABELS[field]}</span>
                    </label>
                  ))}
                </div>
              )}
              {hashKeyDisabledReason ? (
                <span className="form-hint form-hint-warning" data-testid="m3u-hash-key-unavailable">
                  Not available: {hashKeyDisabledReason}
                </span>
              ) : (
                <span className="form-hint">
                  Streams that match on every chosen field count as the same stream. Changing this
                  affects new refreshes only; it does not remove duplicate streams that already exist.
                </span>
              )}
            </div>
          </div>

          {confirmingRehash && (
            <div className="modal-form-group" role="alert" data-testid="m3u-rehash-confirm">
              <span className="form-hint form-hint-warning">
                Saving changes which fields identify this account&apos;s streams, from{' '}
                {account?.hash_key || "Dispatcharr's global default"} to{' '}
                {wantedHashKey || "Dispatcharr's global default"}. {hashKeyOptions?.effect}
              </span>
            </div>
          )}

          {error && <div className="error-message">{error}</div>}
        </div>

        <div className="modal-footer">
          <button
            className="modal-btn modal-btn-secondary"
            onClick={confirmingRehash ? () => setConfirmingRehash(false) : onClose}
            disabled={loading}
          >
            {confirmingRehash ? 'Back' : 'Cancel'}
          </button>
          <button className="modal-btn modal-btn-primary" onClick={handleSave} disabled={loading}>
            {loading
              ? 'Saving...'
              : confirmingRehash
                ? 'Rehash streams and save'
                : isEdit ? 'Save Changes' : 'Create Account'}
          </button>
        </div>
      </div>
    </ModalOverlay>
  );
});

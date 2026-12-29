import { logger } from '../utils/logger';
import { useState, useEffect, useRef, memo } from 'react';
import * as api from '../services/api';
import { useNotifications } from '../contexts/NotificationContext';
import { invalidateServerData } from '../hooks/useServerDataInvalidation';
import { ModalOverlay } from './ModalOverlay';
import { useOwnedDialog } from '../hooks/useOwnedDialog';
import { useResetWhenChanged } from '../hooks/useResetWhenChanged';
import type { DispatcharrAuthMethod, Theme } from '../services/api';
import { baseUrlChanged } from '../utils/outboundBaseUrl';
import './ModalBase.css';
import './SettingsModal.css';

interface SettingsModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSaved: () => void;
}

export const SettingsModal = memo(function SettingsModal({ isOpen, onClose, onSaved }: SettingsModalProps) {
  const { titleId, containerRef } = useOwnedDialog(isOpen);
  const notifications = useNotifications();
  const [url, setUrl] = useState('');
  const [authMethod, setAuthMethod] = useState<DispatcharrAuthMethod>('password');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [apiKeyStored, setApiKeyStored] = useState(false);
  // Channel defaults (stored but not edited in this modal - use Settings tab)
  const [includeChannelNumberInName, setIncludeChannelNumberInName] = useState(false);
  const [channelNumberSeparator, setChannelNumberSeparator] = useState('-');
  const [removeCountryPrefix, setRemoveCountryPrefix] = useState(false);
  const [includeCountryInName, setIncludeCountryInName] = useState(false);
  const [countrySeparator, setCountrySeparator] = useState('|');
  const [timezonePreference, setTimezonePreference] = useState('both');
  const [showStreamUrls, setShowStreamUrls] = useState(true);
  const [hideAutoSyncGroups, setHideAutoSyncGroups] = useState(false);
  const [theme, setTheme] = useState<Theme>('dark');
  const [loading, setLoading] = useState(false);
  const [testing, setTesting] = useState(false);
  const [connectionVerified, setConnectionVerified] = useState<boolean | null>(null);

  // Restore from backup state
  const [showRestore, setShowRestore] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // The stored URL and auth method, to tell when a blank API key can test
  // the stored key (bead 3if4m).
  const [originalUrl, setOriginalUrl] = useState('');
  const [originalAuthMethod, setOriginalAuthMethod] = useState<DispatcharrAuthMethod>('password');

  // Store full settings so we can pass through fields this modal doesn't edit
  const [fullSettings, setFullSettings] = useState<Record<string, unknown> | null>(null);

  // Bead 3an9o: the connection fields stay disabled until this open's
  // settings load settles. The load writes every field, and the fields
  // depend on each other (the auth method picks the credentials, and a passed
  // test covers the whole set), so typing before it answered was either
  // overwritten or left a mixed form. A failed load enables the defaults.
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  // Which open's load may apply: a late answer from an earlier open is dropped.
  const loadGeneration = useRef(0);

  useResetWhenChanged([isOpen], () => {
    setSettingsLoaded(false);
    setShowRestore(false);
  });

  useEffect(() => {
    if (isOpen) {
      loadGeneration.current += 1;
      loadSettings(loadGeneration.current);
    }
  }, [isOpen]);

  const loadSettings = async (generation: number) => {
    try {
      const settings = await api.getSettings();
      if (generation !== loadGeneration.current) return;
      setFullSettings(settings as unknown as Record<string, unknown>);
      setUrl(settings.url);
      setAuthMethod(settings.auth_method || 'password');
      setUsername(settings.username);
      setOriginalUrl(settings.url);
      setOriginalAuthMethod(settings.auth_method || 'password');
      setPassword(''); // Never load password from server
      setApiKey(''); // Never load api_key from server
      // bd-jmi1c (GH #273): prefer the canonical field; fall back to the
      // legacy alias so this bundle still works against an older backend
      // that has not yet been redeployed. Both fields are optional on
      // the response type (bd-jmi1c P1-3 / bd-46g4t), so the final
      // ``?? false`` keeps the setter's boolean contract when both are
      // missing — a defensive case that shouldn't happen against a
      // v0.17.x+ backend but is cheap to handle.
      setApiKeyStored(settings.dispatcharr_api_key_configured ?? settings.api_key_configured ?? false);
      setIncludeChannelNumberInName(settings.include_channel_number_in_name);
      setChannelNumberSeparator(settings.channel_number_separator);
      setRemoveCountryPrefix(settings.remove_country_prefix);
      setIncludeCountryInName(settings.include_country_in_name);
      setCountrySeparator(settings.country_separator);
      setTimezonePreference(settings.timezone_preference);
      setShowStreamUrls(settings.show_stream_urls);
      setHideAutoSyncGroups(settings.hide_auto_sync_groups);
      setTheme(settings.theme || 'dark');
      setConnectionVerified(null);
    } catch (err) {
      logger.error('Failed to load settings:', err);
    } finally {
      if (generation === loadGeneration.current) setSettingsLoaded(true);
    }
  };

  const handleTest = async () => {
    if (!url) {
      setConnectionVerified(false);
      return;
    }
    if (authMethod === 'password' && (!username || !password)) {
      setConnectionVerified(false);
      return;
    }
    // Bead 3if4m: a blank key tests the stored key, server-side, where the
    // save would keep it: an API key install whose URL is unchanged. A new
    // URL needs the key typed, which the backend also requires (xb9i7).
    const canTestStoredKey =
      apiKeyStored && originalAuthMethod === 'api_key' && !baseUrlChanged(url, originalUrl);
    if (authMethod === 'api_key' && !apiKey && !canTestStoredKey) {
      setConnectionVerified(false);
      return;
    }

    setTesting(true);
    setConnectionVerified(null);

    try {
      const result = await api.testConnection(
        authMethod === 'api_key'
          // bd-jmi1c (GH #273): canonical field name for the
          // Dispatcharr REST API key; backend accepts ``api_key`` too
          // for back-compat with older bundles.
          ? { url, auth_method: 'api_key', dispatcharr_api_key: apiKey }
          : { url, auth_method: 'password', username, password }
      );
      setConnectionVerified(result.success);
      if (!result.success && result.message) {
        notifications.error(result.message, 'Connection Failed');
      }
      // ADR-014: a successful connection can still carry a non-blocking notice
      // (an untested Dispatcharr version). Surface it without touching the
      // verified state — saving stays enabled.
      if (result.success && result.warning) {
        notifications.warning(result.warning, 'Dispatcharr Version');
      }
      // A blocked live status page (bead nz3y8) is also non-blocking: the API
      // answered, but live stats and stream probing need this page too.
      if (result.success && result.live_status_warning) {
        notifications.warning(result.live_status_warning, 'Dispatcharr Live Status');
      }
      // A non-admin Dispatcharr user (bead lkckr) connects, but Dispatcharr
      // leaves stream URLs and M3U/EPG addresses out of its answers.
      if (result.success && result.user_level_warning) {
        notifications.warning(result.user_level_warning, 'Dispatcharr User Not Admin');
      }
    } catch (err) {
      logger.error('SettingsModal: connection test failed', err);
      setConnectionVerified(false);
    } finally {
      setTesting(false);
    }
  };

  const handleSave = async () => {
    // Connection must be verified before saving (button is disabled anyway, but double-check)
    if (connectionVerified !== true) {
      return;
    }

    setLoading(true);

    try {
      // Spread fullSettings first so fields this modal doesn't edit (exclusions,
      // probe settings, normalization, etc.) are preserved instead of being
      // reset to Pydantic defaults on the backend.
      await api.saveSettings({
        ...fullSettings,
        url,
        auth_method: authMethod,
        username,
        // Only send password / api key if the user entered a new value;
        // omitting preserves the stored secret on the backend.
        // bd-jmi1c (GH #273): send the canonical
        // ``dispatcharr_api_key`` field name; backend accepts the legacy
        // ``api_key`` alias for one release of back-compat.
        ...(password ? { password } : {}),
        ...(apiKey ? { dispatcharr_api_key: apiKey } : {}),
        include_channel_number_in_name: includeChannelNumberInName,
        channel_number_separator: channelNumberSeparator,
        remove_country_prefix: removeCountryPrefix,
        include_country_in_name: includeCountryInName,
        country_separator: countrySeparator,
        timezone_preference: timezonePreference,
        show_stream_urls: showStreamUrls,
        hide_auto_sync_groups: hideAutoSyncGroups,
        theme: theme,
      } as Parameters<typeof api.saveSettings>[0]);
      // This modal is rendered in two places — behind the Settings tab's Edit
      // button, and by App, which opens it unprompted on a first run. Only one
      // of those owners refreshes the Settings tab's connection summary card,
      // so a save through the other left the card reading "Not configured"
      // until a page reload (bead enhancedchannelmanager-5z7c9, instance 1).
      invalidateServerData('settings');
      onSaved();
      onClose();
      notifications.success('Settings saved successfully');
    } catch (err) {
      logger.error('Failed to save settings:', err);
      notifications.error('Failed to save settings', 'Save Failed');
    } finally {
      setLoading(false);
    }
  };

  const handleRestoreFromBackup = async () => {
    const file = fileInputRef.current?.files?.[0];
    if (!file) {
      notifications.error('Please select a backup file', 'No File Selected');
      return;
    }

    if (!file.name.endsWith('.zip')) {
      notifications.error('Please select a .zip backup file', 'Invalid File');
      return;
    }

    setRestoring(true);

    try {
      const result = await api.restoreBackupInitial(file);
      notifications.success(`Restored ${result.restored_files.length} files from backup`);
      // What the artifact could NOT carry (bead enhancedchannelmanager-gi4zn).
      // This is the disaster-recovery path, a fresh instance with no accounts,
      // so a standard (non-encrypted) artifact always lands here needing
      // first-run setup, and the file count alone never says so. `?? []`
      // because a backend predating the field omits it.
      for (const notice of result.notices ?? []) {
        notifications.warning(notice, 'Account Setup Required');
      }
      onSaved();
      onClose();
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Restore failed', 'Restore Failed');
    } finally {
      setRestoring(false);
    }
  };

  if (!isOpen) return null;

  return (
    <ModalOverlay onClose={onClose} role="dialog" aria-modal="true" aria-labelledby={titleId}>
      <div className="settings-modal modal-container modal-md" ref={containerRef}>
        <div className="modal-header">
          <h2 id={titleId}>Dispatcharr Connection Settings</h2>
          <button className="modal-close-btn" onClick={onClose} aria-label="Close" title="Close">
            <span className="material-icons" aria-hidden="true">close</span>
          </button>
        </div>

        <div className="modal-body modal-body-compact" aria-busy={!settingsLoaded}>
          {!showRestore ? (
            <>
              <div className="modal-form-group">
                <label htmlFor="url">Dispatcharr URL</label>
                <input
                  id="url"
                  type="text"
                  placeholder="http://localhost:9191"
                  value={url}
                  disabled={!settingsLoaded}
                  onChange={(e) => {
                    setUrl(e.target.value);
                    setConnectionVerified(null);
                  }}
                />
              </div>

              <div className="modal-form-group">
                <label>Authentication Method</label>
                <div className="auth-method-toggle" role="tablist" aria-label="Authentication method">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={authMethod === 'password'}
                    className={`auth-method-option ${authMethod === 'password' ? 'is-active' : ''}`}
                    disabled={!settingsLoaded}
                    onClick={() => {
                      setAuthMethod('password');
                      setConnectionVerified(null);
                    }}
                  >
                    Username &amp; Password
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={authMethod === 'api_key'}
                    className={`auth-method-option ${authMethod === 'api_key' ? 'is-active' : ''}`}
                    disabled={!settingsLoaded}
                    onClick={() => {
                      setAuthMethod('api_key');
                      setConnectionVerified(null);
                    }}
                  >
                    API Key
                  </button>
                </div>
                <span className="setup-hint">
                  {authMethod === 'api_key'
                    ? 'Recommended for Dispatcharr 0.23.0+. In Dispatcharr, click your username at the bottom of the sidebar to open the User dialog, select the API & XC tab, and click Generate API Key.'
                    : 'Legacy mode. Dispatcharr 0.23.0+ limits logins to 3/min per IP — API key auth is unaffected.'}
                </span>
              </div>

              {authMethod === 'password' ? (
                <>
                  <div className="modal-form-group">
                    <label htmlFor="username">Username</label>
                    <input
                      id="username"
                      type="text"
                      placeholder="admin"
                      value={username}
                      disabled={!settingsLoaded}
                      onChange={(e) => {
                        setUsername(e.target.value);
                        setConnectionVerified(null);
                      }}
                    />
                  </div>

                  <div className="modal-form-group">
                    <label htmlFor="password">Password</label>
                    <input
                      id="password"
                      type="password"
                      placeholder="Enter password"
                      value={password}
                      disabled={!settingsLoaded}
                      onChange={(e) => {
                        setPassword(e.target.value);
                        setConnectionVerified(null);
                      }}
                    />
                  </div>
                </>
              ) : (
                <div className="modal-form-group">
                  <label htmlFor="api-key">API Key</label>
                  <input
                    id="api-key"
                    type="password"
                    placeholder={apiKeyStored ? 'Leave blank to keep the stored key' : 'Paste API key'}
                    value={apiKey}
                    disabled={!settingsLoaded}
                    onChange={(e) => {
                      setApiKey(e.target.value);
                      setConnectionVerified(null);
                    }}
                    autoComplete="off"
                    aria-describedby={apiKeyStored ? 'api-key-hint' : undefined}
                  />
                  {apiKeyStored && (
                    <span id="api-key-hint" className="setup-hint">
                      Leave blank to keep the stored key. Changing the Dispatcharr URL requires entering the key again.
                    </span>
                  )}
                </div>
              )}
            </>
          ) : (
            <div className="settings-modal-restore">
              <p className="settings-modal-restore-desc">
                Upload an ECM backup file to restore all settings, database, and configuration.
              </p>
              <input
                ref={fileInputRef}
                type="file"
                accept=".zip"
                disabled={restoring}
                className="settings-modal-restore-input"
              />
            </div>
          )}
        </div>

        <div className="modal-footer">
          {!showRestore ? (
            <>
              <button
                className={`modal-btn btn-test ${connectionVerified === true ? 'btn-test-success' : connectionVerified === false ? 'btn-test-failed' : ''}`}
                onClick={handleTest}
                disabled={testing || loading || !settingsLoaded}
              >
                {testing ? 'Testing...' : connectionVerified === true ? 'Connected' : connectionVerified === false ? 'Failed' : 'Test Connection'}
              </button>
              <button className="modal-btn modal-btn-primary btn-primary" onClick={handleSave} disabled={loading || connectionVerified !== true}>
                {loading ? 'Saving...' : 'Save'}
              </button>
              <button className="modal-btn modal-btn-secondary settings-modal-restore-toggle" onClick={() => setShowRestore(true)}>
                <span className="material-icons" style={{ fontSize: '1rem', marginRight: '0.25rem' }}>restore</span>
                Restore from Backup
              </button>
            </>
          ) : (
            <>
              <button className="modal-btn modal-btn-secondary" onClick={() => setShowRestore(false)} disabled={restoring}>
                Back
              </button>
              <button className="modal-btn modal-btn-primary btn-primary" onClick={handleRestoreFromBackup} disabled={restoring}>
                {restoring ? 'Restoring...' : 'Restore'}
              </button>
            </>
          )}
        </div>
      </div>
    </ModalOverlay>
  );
});

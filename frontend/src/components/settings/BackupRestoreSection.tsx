import { useState, useEffect, useRef, useCallback } from 'react';
import * as api from '../../services/api';
import { useNotifications } from '../../contexts/NotificationContext';
import { useServerDataInvalidation } from '../../hooks/useServerDataInvalidation';
import { BackupRestoreModal } from '../BackupRestoreModal';
import { DbasRestoreModal } from '../DbasRestoreModal';
import { DbasRestoreSavedModal } from '../DbasRestoreSavedModal';
import { TypeToConfirmDialog } from '../TypeToConfirmDialog';
import { ConfigurationBackupCard } from './ConfigurationBackupCard';
import { EncryptedBackupCard } from './EncryptedBackupCard';
import { SyncTargetsCard } from './SyncTargetsCard';
import { CloudTargetsCard } from './CloudTargetsCard';
import { BackupScheduleBanner } from './BackupScheduleBanner';
import { OutboundPolicyCard } from './OutboundPolicyCard';
import { DispatcharrBackupsCard } from './DispatcharrBackupsCard';
import { getDateLocale } from '../../utils/formatting';
import './BackupRestoreSection.css';

interface Props {
  isAdmin: boolean;
}

/** The persistent inline error for a failed legacy restore (bead lqfds.1). */
function RestoreFailureMessage({ failure }: { failure: { filename: string; message: string } }) {
  return (
    <div className="error-message restore-failure" role="alert">
      <span className="material-icons" aria-hidden="true">error</span>
      <div>
        <strong>Restore of {failure.filename} failed.</strong> {failure.message}
      </div>
    </div>
  );
}

export function BackupRestoreSection({ isAdmin }: Props) {
  const notifications = useNotifications();
  const [downloading, setDownloading] = useState(false);
  const [exportingYaml, setExportingYaml] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const [restoreResult, setRestoreResult] = useState<api.RestoreResult | null>(null);
  const [showRestoreModal, setShowRestoreModal] = useState(false);
  const [showDbasRestoreModal, setShowDbasRestoreModal] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const downloadingSavedRef = useRef<string | null>(null);

  // Export section selection
  const [exportSections, setExportSections] = useState<{key: string; label: string}[]>([]);
  const [selectedExportSections, setSelectedExportSections] = useState<Set<string>>(new Set());

  // Saved backups
  const [savedBackups, setSavedBackups] = useState<api.SavedBackup[]>([]);
  const [loadingSaved, setLoadingSaved] = useState(false);
  const [deletingFile, setDeletingFile] = useState<string | null>(null);
  // Scoped confirmations for the two destructive actions on this card that had
  // none (bead enhancedchannelmanager-04c0u.12): permanently deleting a saved
  // artifact, and replacing all ECM state from an uploaded one. Both name the
  // exact file, matching the restore-from-saved dialog already below.
  const [deleteTarget, setDeleteTarget] = useState<string | null>(null);
  const [confirmFullRestore, setConfirmFullRestore] = useState<File | null>(null);

  // Restore-from-saved (bead rzhid): legacy full-ZIP restore-saved confirm
  // dialog target, and DBAS-format restore-dbas-saved modal target. GET
  // /backup/saved can't tell the two .zip formats apart (same naming
  // convention) — both actions are offered on every saved .zip row, and the
  // operator picks the one matching how the file was produced.
  const [restoringLegacySaved, setRestoringLegacySaved] = useState<string | null>(null);
  const [legacySavedBusy, setLegacySavedBusy] = useState(false);
  const [dbasSavedTarget, setDbasSavedTarget] = useState<string | null>(null);

  // A failed legacy restore, kept on the card it was started from until the
  // next attempt (bead enhancedchannelmanager-lqfds.1). The toast alone was
  // gone a few seconds later, so an operator who looked away saw no error at
  // all. `source` says which card shows it; `filename` names the artifact.
  const [restoreFailure, setRestoreFailure] = useState<{
    source: 'upload' | 'saved';
    filename: string;
    message: string;
  } | null>(null);

  /**
   * Surface what the artifact could NOT carry (bead
   * enhancedchannelmanager-gi4zn). A standard backup carries no ECM account
   * credentials, so a restore can succeed and still leave nobody able to log
   * in until first-run setup runs. The success toast counts restored files and
   * so can never say that; these come from the server, read off the live
   * post-restore instance. `?? []` because a backend predating the field omits
   * it entirely.
   */
  const announceRestoreNotices = useCallback((result: api.RestoreResult) => {
    for (const notice of result.notices ?? []) {
      notifications.warning(notice, 'Account Setup Required');
    }
  }, [notifications]);

  const loadSavedBackups = useCallback(async () => {
    setLoadingSaved(true);
    try {
      const backups = await api.listSavedBackups();
      setSavedBackups(backups);
    } catch {
      // silent
    } finally {
      setLoadingSaved(false);
    }
  }, []);

  // A DBAS artifact can be produced by a sibling card on this same page (the
  // Encrypted Backup card), which this list cannot see — so it kept showing
  // only the previous artifact, through an in-app navigation away and back,
  // until a full page reload (bead enhancedchannelmanager-5z7c9, instance 3).
  useServerDataInvalidation('saved-backups', loadSavedBackups);

  // Load export sections and saved backups on mount
  useEffect(() => {
    if (!isAdmin) return;
    api.getExportSections().then((sections) => {
      setExportSections(sections);
      setSelectedExportSections(new Set(sections.map(s => s.key)));
    }).catch(() => {});
    loadSavedBackups();
  }, [isAdmin, loadSavedBackups]);

  if (!isAdmin) {
    return (
      <div className="backup-restore-no-access">
        <span className="material-icons">lock</span>
        Only administrators can manage backups.
      </div>
    );
  }

  const allExportSelected = selectedExportSections.size === exportSections.length;

  const toggleExportSection = (key: string) => {
    setSelectedExportSections(prev => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const handleDownloadBackup = async () => {
    setDownloading(true);
    try {
      const response = await fetch(api.getBackupDownloadUrl());
      if (!response.ok) {
        throw new Error('Failed to create backup');
      }
      const blob = await response.blob();
      const disposition = response.headers.get('Content-Disposition');
      const filename = disposition?.match(/filename="(.+)"/)?.[1] || 'ecm-backup.zip';

      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);

      notifications.success('Backup downloaded successfully');
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to create backup', 'Backup Failed');
    } finally {
      setDownloading(false);
    }
  };

  // Saved backups can be gigabytes, so the file is never fetched into memory
  // here: the server is asked first (headers only), and only an accepted
  // download is handed to the browser to stream to disk (bead iyl5r).
  const handleDownloadSaved = async (filename: string) => {
    if (downloadingSavedRef.current) return;
    downloadingSavedRef.current = filename;
    try {
      await api.checkSavedBackupDownload(filename);
      const a = document.createElement('a');
      a.href = api.getSavedBackupDownloadUrl(filename);
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'The backup could not be downloaded.', 'Download Failed');
    } finally {
      downloadingSavedRef.current = null;
    }
  };

  const handleExportYaml = async () => {
    setExportingYaml(true);
    try {
      const sections = allExportSelected ? undefined : Array.from(selectedExportSections);
      const blob = await api.exportBackup(sections);
      const now = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
      const filename = `ecm-export-${now}.yaml`;

      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);

      notifications.success('YAML export downloaded successfully');
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Export failed', 'Export Failed');
    } finally {
      setExportingYaml(false);
    }
  };

  const requestFullRestore = () => {
    const file = fileInputRef.current?.files?.[0];
    if (!file) {
      notifications.error('Please select a backup file', 'No File Selected');
      return;
    }

    if (!file.name.endsWith('.zip')) {
      notifications.error('Please select a .zip backup file', 'Invalid File');
      return;
    }

    setConfirmFullRestore(file);
  };

  const handleRestore = async () => {
    const file = confirmFullRestore;
    if (!file) return;

    setRestoring(true);
    setRestoreResult(null);
    setRestoreFailure(null);

    try {
      const result = await api.restoreBackup(file);
      setRestoreResult(result);
      notifications.success(`Restored ${result.restored_files.length} files from backup`);
      announceRestoreNotices(result);

      setTimeout(() => {
        window.location.reload();
      }, 3000);
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Restore failed';
      setRestoreFailure({ source: 'upload', filename: file.name, message });
      notifications.error(message, 'Restore Failed');
    } finally {
      setRestoring(false);
      setConfirmFullRestore(null);
    }
  };

  const handleConfirmLegacyRestore = async () => {
    if (!restoringLegacySaved) return;
    setLegacySavedBusy(true);
    setRestoreFailure(null);
    try {
      const result = await api.restoreSavedBackup(restoringLegacySaved);
      notifications.success(`Restored ${result.restored_files.length} files from ${restoringLegacySaved}`);
      announceRestoreNotices(result);
      setRestoringLegacySaved(null);
      setTimeout(() => {
        window.location.reload();
      }, 3000);
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Restore failed';
      setRestoreFailure({ source: 'saved', filename: restoringLegacySaved, message });
      // Close the dialog so the reason on the Saved Backups card is in view.
      setRestoringLegacySaved(null);
      notifications.error(message, 'Restore Failed');
    } finally {
      setLegacySavedBusy(false);
    }
  };

  const handleDeleteSaved = async (filename: string) => {
    setDeletingFile(filename);
    try {
      await api.deleteSavedBackup(filename);
      setSavedBackups(prev => prev.filter(b => b.filename !== filename));
      notifications.success('Backup deleted');
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Delete failed', 'Delete Failed');
    } finally {
      setDeletingFile(null);
    }
  };

  const formatBytes = (bytes: number) => {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  };

  return (
    <div className="backup-restore-section">
      {/* One-time "Backups are not scheduled yet" setup nudge (bead ikv8z).
          Scheduled DBAS backup ships OFF by default, so surface the unscheduled
          state prominently to prevent an operator silently keeping zero backups. */}
      <BackupScheduleBanner />

      {/* Where backups can be sent (relocated from the removed Administration
          → Security page, bead 09x38.12; original setting is bead nngkg). */}
      <OutboundPolicyCard />

      {/* "Which mechanism do I need" guidance (bead 09x38.15 item 7). This
          page offers three overlapping-sounding restore paths; a first-time
          operator has no way to tell them apart before reading every card
          below. Text + light markup only — no new tool, just orientation.
          Bead lqfds.2: the Full Backup item used to call that format
          pre-v0.18.0 and only for older files. Download Full Backup still
          writes it, a same-build one restores, and it is the only in-app
          backup carrying ECM's rules and task schedules (a DBAS restore never
          applies journal.db), so each item now says what it is for. */}
      <div className="backup-card backup-chooser-card">
        <div className="backup-card-header">
          <span className="material-icons">help_outline</span>
          <h3>Which one do I need?</h3>
        </div>
        <ul className="backup-chooser-list">
          <li>
            <strong>YAML Export</strong>: a human-readable config file. Use it to version-control
            settings, diff changes, or selectively restore just one section (e.g. only
            Normalization Rules). Does not include logos or uploads.
          </li>
          <li>
            <strong>DBAS Backup (.zip artifact)</strong>: use it for disaster recovery of your
            Dispatcharr setup. It carries M3U accounts, EPG sources, channels and profiles, plus
            ECM's settings, alert methods and logos. It's what scheduled backups produce, previews
            changes before applying (dry run), and supports encryption and cloud upload. It does
            not restore ECM's own rules or task schedules.
          </li>
          <li>
            <strong>Dispatcharr Backup</strong>: Dispatcharr&apos;s own full database backup, made
            and kept by Dispatcharr. It brings back everything in Dispatcharr exactly as it was,
            including what ECM never touches, but nothing of ECM&apos;s own. ECM takes one before
            a DBAS restore and before large bulk channel edits; you restore one in
            Dispatcharr&apos;s own Settings, Backups page, not in ECM.
          </li>
          <li>
            <strong>Full Backup (legacy .zip)</strong>: a copy of ECM's own settings and database,
            including its rules and task schedules, plus uploaded logos. Download Full Backup makes
            one today, and a Full Backup from this build restores on this build or a later one.
            A restore replaces
            ECM's settings and database in one step, with no preview, and does not change
            Dispatcharr. Take one alongside a DBAS backup to keep your ECM rules and schedules.
          </li>
        </ul>
      </div>

      {/* YAML Export (config only) */}
      <div className="backup-card">
        <div className="backup-card-header">
          <span className="material-icons">description</span>
          <h3>Export Configuration (YAML)</h3>
        </div>
        <p className="backup-card-description">
          Export ECM configuration as a single YAML file. Choose which sections to include.
        </p>
        {/* The export's redaction contract, restated for the operator (bead
            enhancedchannelmanager-gi4zn). This box used to say "sensitive data
            (passwords, API keys) are redacted", which is the exact reading that
            made the defect plausible: it names only the secret half of a
            credential, so an operator reasonably concluded the whole provider
            sign-in was covered when the username was not. The gather is now the
            single redaction authority for both this YAML export and the DBAS
            artifact, so all three rules — credential keys, provider identity,
            and credentials inside a URL value — apply here too. Says what the
            file carries and what the operator re-enters, not an inventory of
            redacted key names; docs/user_guide/backup-restore/backup-overview.md
            carries the full list. */}
        <div className="backup-sensitive-warning">
          <span className="material-icons">info</span>
          <span>
            <strong>No working credentials leave in this file.</strong> Passwords, API keys,
            provider usernames, and credentials carried inside a URL are all replaced with a
            placeholder. Your configuration restores; your provider sign-ins do not — re-enter
            those on each M3U account and EPG source.
          </span>
        </div>

        {exportSections.length > 0 && (
          <>
            <div className="export-section-controls">
              <span className="export-section-label">Sections to export:</span>
              <div className="brm-select-actions">
                <button
                  className="brm-link-btn"
                  onClick={() => setSelectedExportSections(new Set(exportSections.map(s => s.key)))}
                >
                  Select all
                </button>
                <button className="brm-link-btn" onClick={() => setSelectedExportSections(new Set())}>
                  Select none
                </button>
              </div>
            </div>
            <div className="export-section-list">
              {exportSections.map((section) => (
                <label key={section.key} className="brm-section-item">
                  <input
                    type="checkbox"
                    checked={selectedExportSections.has(section.key)}
                    onChange={() => toggleExportSection(section.key)}
                  />
                  <span className="brm-section-name">{section.label}</span>
                </label>
              ))}
            </div>
          </>
        )}

        {exportingYaml ? (
          <div className="backup-loading">
            <span className="material-icons spinning">sync</span>
            Exporting...
          </div>
        ) : (
          <button
            className="btn-primary backup-download-btn"
            onClick={handleExportYaml}
            disabled={selectedExportSections.size === 0}
          >
            <span className="material-icons" aria-hidden="true">download</span>
            Export YAML
            {!allExportSelected && selectedExportSections.size > 0 && (
              <span className="export-count-badge">
                {selectedExportSections.size}/{exportSections.length}
              </span>
            )}
          </button>
        )}
      </div>

      {/* Selective Restore from YAML */}
      <div className="backup-card">
        <div className="backup-card-header">
          <span className="material-icons">settings_backup_restore</span>
          <h3>Restore from YAML Export</h3>
        </div>
        <p className="backup-card-description">
          Upload a previously exported YAML file and choose which sections to restore.
          Each section is restored independently — you can pick just what you need.
        </p>
        <button className="btn-primary" onClick={() => setShowRestoreModal(true)}>
          <span className="material-icons" aria-hidden="true">upload_file</span>
          Restore from YAML...
        </button>
      </div>

      {/* Saved Backups */}
      <div className="backup-card">
        <div className="backup-card-header">
          <span className="material-icons">folder</span>
          <h3>Saved Backups</h3>
        </div>
        {/* Both strings in this card described a card that no longer exists
            (bead enhancedchannelmanager-e4iok). The caption called the list
            YAML-only while list_saved_backups globs ecm-backup-*.yaml AND
            *.zip, and the rows below render restore / download / delete for
            DBAS .zip artifacts; the empty state named a "YAML Backup"
            scheduled task, which is not the task that writes what this card
            shows. Both now name what actually lands here and what produces
            it. */}
        <p className="backup-card-description">
          Backups saved on the server, in /config/backups/ — YAML exports and .zip artifacts
          alike, however they were produced. A .zip here is either a DBAS artifact or a full
          backup, and a full backup taken before v0.18.1 also carries TLS certificates and
          uploaded files.
        </p>
        {restoreFailure?.source === 'saved' && (
          <RestoreFailureMessage failure={restoreFailure} />
        )}
        {loadingSaved ? (
          <div className="backup-loading">
            <span className="material-icons spinning">sync</span>
            Loading...
          </div>
        ) : savedBackups.length === 0 ? (
          <div className="saved-backups-empty empty-inline">
            No saved backups yet. Use Configuration Backup below to take one now, or enable a
            schedule on the DBAS Backup task to have them taken automatically.
          </div>
        ) : (
          <div className="saved-backups-list">
            {savedBackups.map((backup) => (
              <div key={backup.filename} className="saved-backup-item">
                <div className="saved-backup-info">
                  <span className="material-icons">description</span>
                  <div>
                    <div className="saved-backup-name">{backup.filename}</div>
                    <div className="saved-backup-meta">
                      {new Date(backup.created_at).toLocaleString(getDateLocale())} &middot; {formatBytes(backup.size_bytes)}
                    </div>
                  </div>
                </div>
                <div className="saved-backup-actions">
                  {backup.type === 'zip' && (
                    <>
                      <button
                        className="btn-secondary saved-backup-btn"
                        onClick={() => setRestoringLegacySaved(backup.filename)}
                        aria-label={`Restore as legacy full backup ${backup.filename}`}
                        title="Restore as full backup (the Download Full Backup format, no preview)"
                      >
                        <span className="material-icons" aria-hidden="true">settings_backup_restore</span>
                      </button>
                      <button
                        className="btn-secondary saved-backup-btn"
                        onClick={() => setDbasSavedTarget(backup.filename)}
                        aria-label={`Restore as DBAS backup ${backup.filename}`}
                        title="Restore as DBAS backup (v0.18.0+ format, dry-run first)"
                      >
                        <span className="material-icons" aria-hidden="true">restore</span>
                      </button>
                    </>
                  )}
                  <a
                    href={api.getSavedBackupDownloadUrl(backup.filename)}
                    className="btn-secondary saved-backup-btn"
                    download
                    onClick={(e) => {
                      // Ask the server first: a refused download is a JSON body
                      // that the browser would show as raw text (bead iyl5r).
                      e.preventDefault();
                      void handleDownloadSaved(backup.filename);
                    }}
                    aria-label={`Download ${backup.filename}`}
                    title="Download"
                  >
                    <span className="material-icons" aria-hidden="true">download</span>
                  </a>
                  <button
                    className="btn-secondary saved-backup-btn saved-backup-delete"
                    onClick={() => setDeleteTarget(backup.filename)}
                    disabled={deletingFile === backup.filename}
                    aria-label={`${deletingFile === backup.filename ? 'Deleting backup…' : 'Delete backup'} ${backup.filename}`}
                    title={deletingFile === backup.filename ? 'Deleting backup…' : 'Delete backup'}
                  >
                    <span className="material-icons" aria-hidden="true">
                      {deletingFile === backup.filename ? 'hourglass_empty' : 'delete'}
                    </span>
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* One-click standard DBAS artifact (bead enhancedchannelmanager-pui76).
          Placed immediately above the encrypted card so the two DBAS producers
          are adjacent and this card's "use Encrypted Backup below" pointer
          lands on the next thing the operator sees. */}
      <ConfigurationBackupCard />

      {/* Encrypted Backup (Migration) — ADR-012 D12 / u81kh */}
      <EncryptedBackupCard />

      {/* THE ORDER OF THESE THREE CARDS IS LOAD-BEARING (bead
          enhancedchannelmanager-pui76, review round 2). "Create Full Backup"
          used to render ABOVE both DBAS producers, so the first backup control
          an operator met was the legacy full one, while this page's own
          "Which one do I need?" helper recommends DBAS for disaster recovery
          and the full format only for ECM's rules and schedules. The
          legacy artifact is also the riskier one to hold: unlike the DBAS
          artifact it carries TLS private keys and uploaded playlists, so the
          neighbouring DBAS card's redaction language must not be easy to read
          across onto it. Both reasons point the same way: the deprecated
          producer goes last, behind its own divider. */}
      <div className="backup-section-divider">
        <span>Full System Backup (legacy)</span>
      </div>

      {/* Full ZIP Backup */}
      <div className="backup-card">
        <div className="backup-card-header">
          <span className="material-icons">cloud_download</span>
          <h3>Create Full Backup</h3>
        </div>
        {/* Bead enhancedchannelmanager-04c0u.13. Both strings described an
            artifact this build no longer produces. The card promised TLS
            certificates and M3U files; since BACKUP_DIRS narrowed to
            ["uploads/logos"] the archive carries neither, and an operator who
            rebuilt a container trusting that promise would find the TLS private
            key permanently gone — there is no second copy. The warning named
            "certificates" for the same reason. What IS still sensitive here is
            real and unchanged: the archive is plaintext, and settings.json masks
            credential-class fields by NAME, so it keeps the Dispatcharr
            username. */}
        <p className="backup-card-description">
          Download a full backup of settings, the database, and uploaded logos. It does{' '}
          <strong>not</strong> include TLS certificates or uploaded M3U files — copy
          /config/tls and /config/m3u_uploads separately if you need them.
        </p>
        <div className="backup-sensitive-warning warning-level">
          <span className="material-icons">warning</span>
          <span>
            This backup contains sensitive data. It is plaintext and is not a redacted
            artifact — it keeps your Dispatcharr username and any text you authored. Treat
            the file as a secret.
          </span>
        </div>
        {downloading ? (
          <div className="backup-loading">
            <span className="material-icons spinning">sync</span>
            Creating backup...
          </div>
        ) : (
          <button className="btn-primary backup-download-btn" onClick={handleDownloadBackup}>
            <span className="material-icons" aria-hidden="true">download</span>
            Download Full Backup
          </button>
        )}
      </div>

      {/* Cross-Instance Sync — epic i39wu / nnl9s */}
      <SyncTargetsCard />

      {/* Cloud upload destinations for DBAS backup — relocated from the removed Export tab (vrrxv / 1w428) */}
      <div className="backup-card">
        <CloudTargetsCard />
      </div>

      {/* DBAS artifact restore (.zip, incl. encrypted) — bead 7euap */}
      <div className="backup-card">
        <div className="backup-card-header">
          <span className="material-icons">restore</span>
          <h3>Restore DBAS Backup</h3>
        </div>
        <p className="backup-card-description">
          Restore a v0.18.0 backup artifact (.zip) — the format produced by Configuration Backup,
          scheduled backups, and Encrypted Backup (Migration). Preview the changes first (dry
          run), then apply. Encrypted artifacts prompt for the passphrase.
        </p>
        <button className="btn-primary" onClick={() => setShowDbasRestoreModal(true)}>
          <span className="material-icons" aria-hidden="true">upload_file</span>
          Restore from artifact...
        </button>
      </div>

      {/* Dispatcharr's own backups: list, take, download (bead ppx8o) */}
      <DispatcharrBackupsCard />

      {/* Full ZIP Restore */}
      <div className="backup-card">
        <div className="backup-card-header">
          <span className="material-icons">cloud_upload</span>
          <h3>Restore Full Backup</h3>
        </div>
        <p className="backup-card-description">
          Upload a previously created ECM backup (.zip) to restore your entire configuration.
        </p>

        <div className="restore-warning">
          <span className="material-icons">warning</span>
          <span>
            Restoring from a backup will replace all current settings, database records, and uploaded files.
            The page will reload automatically after restore completes.
          </span>
        </div>

        <div className="restore-file-input">
          {/* Visible label programmatically associated with the file chooser
              so AT announces the control's purpose and accepted .zip format
              (bead enhancedchannelmanager-db8ae). */}
          <label className="restore-file-label" htmlFor="restoreFullBackupFile">
            Choose ECM full-backup ZIP (.zip)
          </label>
          <input
            id="restoreFullBackupFile"
            ref={fileInputRef}
            type="file"
            accept=".zip"
            disabled={restoring}
          />
          {restoring ? (
            <div className="backup-loading">
              <span className="material-icons spinning">sync</span>
              Restoring...
            </div>
          ) : (
            <button className="btn-primary" onClick={requestFullRestore}>
              Restore
            </button>
          )}
        </div>

        {restoreFailure?.source === 'upload' && (
          <RestoreFailureMessage failure={restoreFailure} />
        )}

        {restoreResult && (
          <div className="restore-result">
            <div className="restore-result-header">
              <span className="material-icons">check_circle</span>
              Restore Complete
            </div>
            <div className="restore-result-details">
              <strong>Backup version:</strong> {restoreResult.backup_version}<br />
              <strong>Backup date:</strong> {restoreResult.backup_date}<br />
              <strong>Files restored:</strong> {restoreResult.restored_files.length}<br />
              Reloading page...
            </div>
            {(restoreResult.notices ?? []).map((notice) => (
              <div className="warning-message" key={notice} role="status">
                <span className="material-icons" aria-hidden="true">warning</span>
                {notice}
              </div>
            ))}
          </div>
        )}
      </div>

      {showRestoreModal && (
        <BackupRestoreModal onClose={() => setShowRestoreModal(false)} />
      )}

      {showDbasRestoreModal && (
        <DbasRestoreModal onClose={() => setShowDbasRestoreModal(false)} />
      )}

      {restoringLegacySaved && (
        <TypeToConfirmDialog
          title="Restore Saved Backup"
          message={
            <>
              This replaces all current settings, database records, and uploaded files with the
              contents of <strong>{restoringLegacySaved}</strong>. The page reloads automatically
              once the restore completes. This cannot be undone.
            </>
          }
          confirmText={restoringLegacySaved}
          confirmLabel="Restore this backup"
          busy={legacySavedBusy}
          onCancel={() => setRestoringLegacySaved(null)}
          onConfirm={handleConfirmLegacyRestore}
        />
      )}

      {dbasSavedTarget && (
        <DbasRestoreSavedModal
          filename={dbasSavedTarget}
          onClose={() => setDbasSavedTarget(null)}
        />
      )}

      {deleteTarget && (
        <TypeToConfirmDialog
          title="Delete Saved Backup"
          message={
            <>
              This permanently removes <strong>{deleteTarget}</strong> from the
              server. If it is your only copy, download it first — deleting a
              recovery artifact cannot be undone.
            </>
          }
          confirmText={deleteTarget}
          confirmLabel="Delete this backup"
          busy={deletingFile === deleteTarget}
          onCancel={() => setDeleteTarget(null)}
          onConfirm={async () => {
            await handleDeleteSaved(deleteTarget);
            setDeleteTarget(null);
          }}
        />
      )}

      {confirmFullRestore && (
        <TypeToConfirmDialog
          title="Restore Full Backup"
          message={
            <>
              This will replace all current settings, database records, and
              uploaded files with the contents of{' '}
              <strong>{confirmFullRestore.name}</strong>. The page reloads once
              the restore completes. This cannot be undone.
            </>
          }
          confirmText={confirmFullRestore.name}
          confirmLabel="Restore this backup"
          busy={restoring}
          onCancel={() => setConfirmFullRestore(null)}
          onConfirm={handleRestore}
        />
      )}
    </div>
  );
}

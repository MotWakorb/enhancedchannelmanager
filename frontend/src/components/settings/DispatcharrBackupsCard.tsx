/**
 * DispatcharrBackupsCard: Dispatcharr's OWN backups (bead ppx8o).
 *
 * A Dispatcharr backup is a full dump of Dispatcharr's database, made and
 * stored by Dispatcharr. It is not an ECM (DBAS) backup. From here an
 * administrator can list them, take one now and download one; restoring,
 * uploading, deleting and scheduling stay in Dispatcharr's own UI.
 *
 * Downloads go through ECM's admin-only proxy, so the browser never holds a
 * Dispatcharr download token, and ECM keeps no copy of the archive.
 *
 * No `isAdmin` prop: this card only ever mounts inside BackupRestoreSection,
 * which already gates the whole page on admin.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import * as api from '../../services/api';
import type { DispatcharrBackup, DispatcharrBackupList } from '../../services/api';
import { useNotifications } from '../../contexts/NotificationContext';
import { getDateLocale } from '../../utils/formatting';

const POLL_MS = 2000;
const MAX_POLLS = 150;

function formatSize(bytes: number | null): string {
  if (bytes === null || bytes === undefined) return 'size unknown';
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} bytes`;
}

const TRIGGER_TEXT: Record<string, string> = {
  dbas_restore: 'Automatic, before a DBAS restore',
  bulk_channel_edit: 'Automatic, before a bulk channel edit',
  manual: 'Taken from ECM',
};

function origin(backup: DispatcharrBackup): string {
  if (!backup.taken_by_ecm) return 'Not taken by ECM';
  return TRIGGER_TEXT[backup.taken_by_ecm.trigger] ?? 'Taken by ECM';
}

export function DispatcharrBackupsCard() {
  const notifications = useNotifications();
  const [data, setData] = useState<DispatcharrBackupList | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [taking, setTaking] = useState(false);
  const mounted = useRef(true);

  const load = useCallback(async () => {
    try {
      const listing = await api.listDispatcharrBackups();
      if (!mounted.current) return;
      setData(listing);
      setLoadError(null);
    } catch (err) {
      if (!mounted.current) return;
      setLoadError(err instanceof Error ? err.message : 'Dispatcharr backups could not be listed.');
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    void load();
    return () => {
      mounted.current = false;
    };
  }, [load]);

  const handleTakeNow = async () => {
    setTaking(true);
    try {
      const { task_id: taskId } = await api.createDispatcharrBackup();
      for (let poll = 0; poll < MAX_POLLS && mounted.current; poll += 1) {
        await new Promise((resolve) => setTimeout(resolve, POLL_MS));
        const status = await api.getDispatcharrBackupStatus(taskId);
        if (status.state === 'completed') {
          notifications.success(`Dispatcharr finished the backup ${status.filename ?? ''}`.trim(), 'Dispatcharr Backup');
          await load();
          return;
        }
        if (status.state === 'failed') {
          notifications.error(status.reason ?? 'Dispatcharr reported that the backup failed.', 'Dispatcharr Backup Failed');
          return;
        }
      }
      if (mounted.current) {
        notifications.info('Dispatcharr is still taking the backup. Refresh the list later.', 'Dispatcharr Backup');
      }
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'The backup could not be started.', 'Dispatcharr Backup Failed');
    } finally {
      if (mounted.current) setTaking(false);
    }
  };

  const support = data?.support;
  const unsupported = support && !support.supported;
  const retention = data?.settings?.automatic_retention ?? 5;
  const threshold = data?.settings?.bulk_channel_threshold ?? 50;

  return (
    <div className="backup-card dispatcharr-backups-card">
      <div className="backup-card-header">
        <span className="material-icons">dns</span>
        <h3>Dispatcharr Backups</h3>
      </div>
      <p className="backup-card-description">
        Dispatcharr&apos;s own backups: a full copy of Dispatcharr&apos;s database, kept on
        Dispatcharr. They are not ECM (DBAS) backups, and you restore one in Dispatcharr
        (Settings, Backups), not in ECM. ECM takes one automatically before a DBAS restore and
        before a bulk channel edit of {threshold} or more channels, keeps its newest {retention}{' '}
        automatic ones, and never deletes any other backup.
      </p>
      <div className="backup-sensitive-warning warning-level">
        <span className="material-icons">warning</span>
        <span>
          A Dispatcharr backup holds your provider logins and passwords. Treat a downloaded file
          as a secret.
        </span>
      </div>

      {unsupported && (
        <p className="backup-card-description" role="status">
          <span className="material-icons" aria-hidden="true">block</span> {support?.reason}
        </p>
      )}
      {loadError && (
        <p className="backup-card-description" role="status">{loadError}</p>
      )}

      <div className="dispatcharr-backups-actions">
        <button
          className="btn-primary"
          onClick={handleTakeNow}
          disabled={taking || !support?.supported}
          title={unsupported ? support?.reason ?? undefined : undefined}
        >
          <span className={`material-icons${taking ? ' spinning' : ''}`} aria-hidden="true">
            {taking ? 'sync' : 'backup'}
          </span>
          {taking ? 'Taking backup...' : 'Take a Dispatcharr backup now'}
        </button>
        <button className="btn-secondary" onClick={() => void load()} disabled={taking}>
          <span className="material-icons" aria-hidden="true">refresh</span>
          Refresh
        </button>
      </div>

      {support?.supported && data && data.backups.length === 0 && (
        <p className="backup-card-description">Dispatcharr has no backups yet.</p>
      )}
      {support?.supported && data && data.backups.length > 0 && (
        <div className="saved-backups-list dispatcharr-backups-list" role="list">
          {data.backups.map((backup) => (
            <div key={backup.name} className="saved-backup-item" role="listitem">
              <div className="saved-backup-info">
                <div className="saved-backup-name">{backup.name}</div>
                <div className="saved-backup-meta">
                  {backup.created ? new Date(backup.created).toLocaleString(getDateLocale()) : 'time unknown'}
                  {' · '}
                  {formatSize(backup.size)}
                  {' · '}
                  {origin(backup)}
                </div>
              </div>
              <a
                href={api.getDispatcharrBackupDownloadUrl(backup.name)}
                className="btn-secondary saved-backup-btn"
                download={backup.name}
                aria-label={`Download ${backup.name}`}
                title="Download"
              >
                <span className="material-icons" aria-hidden="true">download</span>
              </a>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

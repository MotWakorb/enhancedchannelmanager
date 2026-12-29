/**
 * Unit tests for BackupRestoreSection component.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { BackupRestoreSection } from './BackupRestoreSection';
import { settingsSectionHeading } from '../settingsSections';

// Mock the API module
vi.mock('../../services/api', () => ({
  getBackupDownloadUrl: vi.fn(() => '/api/backup/create'),
  restoreBackup: vi.fn(),
  exportBackup: vi.fn(),
  validateBackup: vi.fn(),
  restoreBackupYaml: vi.fn(),
  getExportSections: vi.fn(() => Promise.resolve([
    { key: 'settings', label: 'Settings' },
    { key: 'tag_groups', label: 'Tag Groups' },
    { key: 'ffmpeg_profiles', label: 'FFmpeg Profiles' },
  ])),
  listSavedBackups: vi.fn(() => Promise.resolve([])),
  getSavedBackupDownloadUrl: vi.fn((f: string) => `/api/backup/saved/${f}`),
  checkSavedBackupDownload: vi.fn(),
  deleteSavedBackup: vi.fn(),
  restoreSavedBackup: vi.fn(),
  restoreDbasBackupSaved: vi.fn(),
  getSettings: vi.fn(() => Promise.resolve({ url: '', ssrf_outbound_mode: 'lan_friendly' })),
  getTaskHistory: vi.fn(() => Promise.resolve({ history: [] })),
  saveSecurityMode: vi.fn(),
}));

// Mock the one-time backup-schedule setup banner (bead ikv8z) — it has its own
// test suite and makes its own getTaskSchedules call, which this suite's api
// mock doesn't stub.
vi.mock('./BackupScheduleBanner', () => ({
  BackupScheduleBanner: () => null,
}));

// Mock BackupRestoreModal to avoid complex rendering
vi.mock('../BackupRestoreModal', () => ({
  BackupRestoreModal: ({ onClose }: { onClose: () => void }) => (
    <div data-testid="backup-restore-modal">
      <button onClick={onClose}>Close Modal</button>
    </div>
  ),
}));

// Mock DbasRestoreSavedModal (bead rzhid) — it has its own test suite;
// stub it here so this suite only asserts it opens with the right filename.
vi.mock('../DbasRestoreSavedModal', () => ({
  DbasRestoreSavedModal: ({ filename, onClose }: { filename: string; onClose: () => void }) => (
    <div data-testid="dbas-restore-saved-modal">
      {filename}
      <button onClick={onClose}>Close DBAS Modal</button>
    </div>
  ),
}));

// Mock notification context
const mockSuccess = vi.fn();
const mockError = vi.fn();
const mockWarning = vi.fn();
vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => ({
    success: mockSuccess,
    error: mockError,
    warning: mockWarning,
    info: vi.fn(),
  }),
}));

// CloudTargetsCard (a child) uses the backup-destination prompt context (bead
// s5a3o); stub it so this section test renders without the provider.
vi.mock('../../contexts/BackupDestinationPromptContext', () => ({
  useBackupDestinationPrompt: () => ({ promptBackupDestination: vi.fn() }),
}));

import * as api from '../../services/api';

/**
 * Clear the scoped restore/delete confirmation (bead
 * enhancedchannelmanager-04c0u.12). Typing the artifact's own name is what
 * enables the confirm button, so the helper takes the name it must match.
 */
function confirmFullRestoreOf(filename: string) {
  fireEvent.change(screen.getByLabelText(new RegExp(`type ${filename} to confirm`, 'i')), {
    target: { value: filename },
  });
  fireEvent.click(screen.getByRole('button', { name: /^restore this backup$/i }));
}

describe('BackupRestoreSection', () => {
  beforeEach(() => {
    // resetAllMocks, not clearAllMocks (bead lqfds.4). Clearing keeps queued
    // mockResolvedValueOnce values and any mockResolvedValue a test set, so a
    // test that fails before consuming its queue hands those responses to the
    // next test. Reset drains both and puts each vi.fn(impl) in the api mock
    // factory back to its default implementation. Every beforeEach in this
    // file resets for the same reason.
    vi.resetAllMocks();
    globalThis.fetch = vi.fn();
  });

  describe('when not admin', () => {
    it('shows no-access message', () => {
      render(<BackupRestoreSection isAdmin={false} />);
      expect(screen.getByText(/only administrators/i)).toBeInTheDocument();
    });

    it('does not show backup or restore buttons', () => {
      render(<BackupRestoreSection isAdmin={false} />);
      expect(screen.queryByText('Export YAML')).not.toBeInTheDocument();
      expect(screen.queryByText('Restore')).not.toBeInTheDocument();
    });
  });

  describe('when admin', () => {
    it('renders all sections', async () => {
      render(<BackupRestoreSection isAdmin={true} />);
      expect(screen.getByText('Export Configuration (YAML)')).toBeInTheDocument();
      expect(screen.getByText('Restore from YAML Export')).toBeInTheDocument();
      expect(screen.getByText('Create Full Backup')).toBeInTheDocument();
      expect(screen.getByText('Restore Full Backup')).toBeInTheDocument();

      // Let the mount-time fetch settle (getExportSections + listSavedBackups) so
      // the resulting state updates happen inside act() — otherwise React logs an
      // act() warning for the un-awaited effects that run after the test body.
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    it('renders the relocated backup destination policy card (bead 09x38.12)', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      await waitFor(() => {
        expect(screen.getByText('Where backups can be sent')).toBeInTheDocument();
      });
      expect(screen.getByTestId('outbound-mode-lan_friendly')).toBeInTheDocument();
      expect(screen.getByTestId('outbound-mode-public_only')).toBeInTheDocument();
    });

    // The section's own "Backup & Restore" heading moved into the route
    // breadcrumb (SYSTEM / SETTINGS / BACKUP & RESTORE), so the section must no
    // longer render it itself — and the breadcrumb source must still supply it.
    it('does not render its own page heading, leaving it to the route breadcrumb', async () => {
      render(<BackupRestoreSection isAdmin={true} />);
      expect(screen.queryByRole('heading', { name: 'Backup & Restore' })).not.toBeInTheDocument();
      expect(settingsSectionHeading('backup-restore').title).toBe('Backup & Restore');

      // Let mount-time fetches settle.
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    it('renders the "which one do I need" mechanism-chooser guidance ahead of the cards it explains (bead 09x38.15 item 7)', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      const chooserCard = screen.getByText('Which one do I need?').closest('.backup-chooser-card') as HTMLElement;
      expect(chooserCard).not.toBeNull();
      expect(within(chooserCard).getByText(/^YAML Export$/)).toBeInTheDocument();
      expect(within(chooserCard).getByText(/DBAS Backup \(\.zip artifact\)/)).toBeInTheDocument();
      expect(within(chooserCard).getByText(/Full Backup \(legacy \.zip\)/)).toBeInTheDocument();

      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    // Bead enhancedchannelmanager-lqfds.2. The chooser called the Full Backup
    // the pre-v0.18.0 format, "only needed to restore an older backup file".
    // Download Full Backup still writes it, a Full Backup from this build
    // restores (lqfds.1), and it is the only in-app backup that carries ECM's
    // rules and task schedules, which a DBAS restore does not apply.
    it('describes the Full Backup as a current format with its own job (bead lqfds.2)', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      const chooserCard = screen.getByText('Which one do I need?').closest('.backup-chooser-card') as HTMLElement;
      expect(chooserCard).not.toHaveTextContent(/pre-v0\.18/i);
      expect(chooserCard).not.toHaveTextContent(/older backup file/i);
      const fullItem = within(chooserCard).getByText(/Full Backup \(legacy \.zip\)/).closest('li') as HTMLElement;
      expect(fullItem).toHaveTextContent(/Download Full Backup makes one today/i);
      expect(fullItem).toHaveTextContent(/rules and task schedules/i);
      const dbasItem = within(chooserCard).getByText(/DBAS Backup \(\.zip artifact\)/).closest('li') as HTMLElement;
      expect(dbasItem).toHaveTextContent(/does not restore ECM's own rules or task schedules/i);

      const savedCard = screen
        .getByRole('heading', { name: 'Saved Backups' })
        .closest('.backup-card') as HTMLElement;
      expect(within(savedCard).getByText(/Backups saved on the server/i)).toHaveTextContent(
        /taken before v0\.18\.1 also carries TLS certificates/i,
      );

      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    // Bead enhancedchannelmanager-pui76. Seven action buttons on this page and
    // exactly one produced a DBAS artifact — the encrypted one, behind a
    // 12-character passphrase and an unrecoverable-loss acknowledgement. The
    // page's own "Which one do I need?" helper recommends the DBAS format for
    // disaster recovery and then offered no control that produced it.
    it('offers a one-click configuration backup, placed above the encrypted card (bead pui76)', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      const configCard = screen.getByTestId('configuration-backup-card');
      const encryptedHeading = screen.getByRole('heading', { name: 'Encrypted Backup (Migration)' });
      expect(configCard).toBeInTheDocument();
      expect(
        configCard.compareDocumentPosition(encryptedHeading) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();

      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    // Bead enhancedchannelmanager-pui76, review round 2. The page's own "Which
    // one do I need?" helper recommends the DBAS format for disaster recovery
    // and the full backup only for ECM's rules and schedules, while the
    // deprecated producer rendered first, so it was the first backup control
    // an operator met. It is also the riskier artifact to hold — plaintext, and
    // not a redacted artifact — which makes it the last thing that should sit
    // next to the DBAS cards' redaction language. (The "TLS private keys,
    // uploaded playlists" reason this comment used to give stopped being true in
    // 0.18.1: BACKUP_DIRS is ["uploads/logos"], bead 04c0u.13. A pre-v0.18.1
    // .zip on disk still carries them, which is what the caption test below is
    // about.)
    it('renders the deprecated full-backup producer last, below both DBAS cards (bead pui76)', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      const configCard = screen.getByTestId('configuration-backup-card');
      const encryptedHeading = screen.getByRole('heading', { name: 'Encrypted Backup (Migration)' });
      const fullBackupHeading = screen.getByRole('heading', { name: 'Create Full Backup' });

      for (const dbasCard of [configCard, encryptedHeading]) {
        expect(
          dbasCard.compareDocumentPosition(fullBackupHeading) & Node.DOCUMENT_POSITION_FOLLOWING,
        ).toBeTruthy();
      }

      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    // Bead enhancedchannelmanager-pui76, review round 2. `list_saved_backups`
    // globs ecm-backup-*.zip as well as *.yaml, so a pre-v0.18.1 full backup —
    // TLS private keys, raw uploads — is listed in this card too. Calling every
    // .zip here a DBAS artifact tells the operator the riskiest file on the
    // list is the redacted one.
    it('does not claim every listed .zip is a DBAS artifact (bead pui76)', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      const savedCard = screen
        .getByRole('heading', { name: 'Saved Backups' })
        .closest('.backup-card') as HTMLElement;
      const caption = within(savedCard).getByText(/Backups saved on the server/i);

      expect(caption).not.toHaveTextContent(/DBAS \.zip artifacts and YAML/i);
      // A .zip on this list is one of two formats, and the caption says which
      // and what the other one carries.
      expect(caption).toHaveTextContent(/DBAS artifact/i);
      expect(caption).toHaveTextContent(/full backup/i);
      expect(caption).toHaveTextContent(/TLS certificates/i);

      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    // Bead enhancedchannelmanager-e4iok. The caption called the card YAML-only
    // while the list beneath it renders DBAS .zip artifacts with restore,
    // download and delete actions, and the empty state named a "YAML Backup"
    // scheduled task as the way to get one — which is not the task that writes
    // what this card shows.
    it('describes Saved Backups by what it actually lists (bead e4iok)', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      const savedCard = screen
        .getByRole('heading', { name: 'Saved Backups' })
        .closest('.backup-card') as HTMLElement;
      expect(savedCard).not.toBeNull();
      expect(savedCard).not.toHaveTextContent(/YAML backups saved on the server/i);
      expect(savedCard).not.toHaveTextContent(/Enable the YAML Backup scheduled task/i);

      await waitFor(() => {
        expect(within(savedCard).getByText(/No saved backups yet/i)).toBeInTheDocument();
      });
      // The empty state points at the two things that actually produce one.
      expect(within(savedCard).getByText(/Configuration Backup/i)).toBeInTheDocument();
      expect(within(savedCard).getByText(/DBAS Backup/i)).toBeInTheDocument();
    });

    it('names every current DBAS artifact producer in the restore guidance', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      const restoreCard = screen
        .getByRole('heading', { name: 'Restore DBAS Backup' })
        .closest('.backup-card') as HTMLElement;
      expect(restoreCard).not.toBeNull();
      expect(restoreCard).toHaveTextContent(/Configuration Backup/i);
      expect(restoreCard).toHaveTextContent(/scheduled backups/i);
      expect(restoreCard).toHaveTextContent(/Encrypted Backup \(Migration\)/i);

      // Let the section's mount-time requests settle before teardown.
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    it('renders YAML export button', async () => {
      render(<BackupRestoreSection isAdmin={true} />);
      expect(screen.getByText('Export YAML')).toBeInTheDocument();

      // Let mount-time fetches settle.
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    it('renders full backup download button', async () => {
      render(<BackupRestoreSection isAdmin={true} />);
      expect(screen.getByText('Download Full Backup')).toBeInTheDocument();

      // Let mount-time fetches settle.
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    // Bead enhancedchannelmanager-gi4zn. The previous assertion matched
    // /redacted in the export/i, which the SUPERSEDED copy ("sensitive data
    // (passwords, API keys) are redacted in the export") satisfied — so it
    // could not fail while the panel described the old, narrower contract.
    // These assert the two rules that copy omitted (provider identity, and
    // credentials inside a URL value) plus the re-entry consequence, so
    // reverting to a credentials-only sentence fails the test.
    it('tells the operator the YAML export drops provider identity and URL credentials too', async () => {
      render(<BackupRestoreSection isAdmin={true} />);
      const warning = screen.getByText(/No working credentials leave in this file/i)
        .closest('.backup-sensitive-warning') as HTMLElement;
      expect(warning).not.toBeNull();
      expect(warning.textContent).toMatch(/provider usernames/i);
      expect(warning.textContent).toMatch(/inside a URL/i);
      expect(warning.textContent).toMatch(/re-enter/i);

      // Let mount-time fetches settle.
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    it('shows sensitive data warning on full backup', async () => {
      render(<BackupRestoreSection isAdmin={true} />);
      expect(screen.getByText(/contains sensitive data/i)).toBeInTheDocument();

      // Let mount-time fetches settle.
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    // Bead enhancedchannelmanager-04c0u.13. This card is where an operator
    // decides whether the full backup covers their TLS material, and it promised
    // "TLS certificates, and M3U files" for a build whose BACKUP_DIRS is
    // ["uploads/logos"]. Believing it costs the operator their only copy of a
    // TLS private key on the next container rebuild. Nothing pinned the string,
    // so the code narrowed and the promise stayed. Now it is pinned in the
    // direction that matters: the card may not claim material the archive does
    // not carry.
    it('does not promise TLS certificates or M3U files in the full backup (bead 04c0u.13)', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      const fullBackupCard = screen
        .getByRole('heading', { name: 'Create Full Backup' })
        .closest('.backup-card') as HTMLElement;
      expect(fullBackupCard).not.toBeNull();

      const description = fullBackupCard.querySelector(
        '.backup-card-description',
      ) as HTMLElement;
      expect(description.textContent).toMatch(/uploaded logos/i);
      expect(description.textContent).toMatch(/not\s+include TLS certificates or uploaded M3U files/i);

      const warning = fullBackupCard.querySelector(
        '.backup-sensitive-warning',
      ) as HTMLElement;
      expect(warning.textContent).not.toMatch(/certificate/i);
      expect(warning.textContent).toMatch(/plaintext/i);

      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    it('renders file input for zip files', async () => {
      render(<BackupRestoreSection isAdmin={true} />);
      const fileInput = document.querySelector('input[type="file"][accept=".zip"]');
      expect(fileInput).toBeInTheDocument();

      // Let mount-time fetches settle.
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    it('exposes a unique accessible name on the full-backup ZIP chooser announcing the .zip format (bead db8ae)', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      // getByLabelText must locate the control uniquely -- the visible label
      // text is programmatically associated via htmlFor/id (WCAG 1.3.1,
      // 3.3.2, 4.1.2), and the accepted .zip format is part of the name.
      const fileInput = screen.getByLabelText(/choose ecm full-backup zip/i);
      expect(fileInput).toHaveAttribute('type', 'file');
      expect(fileInput).toHaveAttribute('accept', '.zip');
      expect(fileInput).toHaveAccessibleName(/\.zip/i);

      // Let mount-time fetches settle.
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    it('shows warning about full restore replacing data', async () => {
      render(<BackupRestoreSection isAdmin={true} />);
      expect(screen.getByText(/replace all current settings/i)).toBeInTheDocument();

      // Let mount-time fetches settle.
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });
  });

  describe('YAML export', () => {
    it('triggers YAML download on button click', async () => {
      const mockBlob = new Blob(['yaml-data'], { type: 'text/yaml' });
      vi.mocked(api.exportBackup).mockResolvedValue(mockBlob);

      const mockUrl = 'blob:http://test/mock-url';
      globalThis.URL.createObjectURL = vi.fn(() => mockUrl);
      globalThis.URL.revokeObjectURL = vi.fn();

      render(<BackupRestoreSection isAdmin={true} />);

      // Wait for sections to load before clicking
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });

      fireEvent.click(screen.getByText('Export YAML'));

      await waitFor(() => {
        expect(api.exportBackup).toHaveBeenCalled();
      });

      await waitFor(() => {
        expect(mockSuccess).toHaveBeenCalledWith('YAML export downloaded successfully');
      });
    });

    it('shows error on export failure', async () => {
      vi.mocked(api.exportBackup).mockRejectedValue(new Error('Export failed'));

      render(<BackupRestoreSection isAdmin={true} />);

      // Wait for sections to load
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });

      fireEvent.click(screen.getByText('Export YAML'));

      await waitFor(() => {
        expect(mockError).toHaveBeenCalledWith('Export failed', 'Export Failed');
      });
    });

    it('renders section checkboxes', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
        expect(screen.getByText('Tag Groups')).toBeInTheDocument();
        expect(screen.getByText('FFmpeg Profiles')).toBeInTheDocument();
      });

      // All should be pre-selected
      const checkboxes = screen.getAllByRole('checkbox');
      expect(checkboxes.filter(cb => (cb as HTMLInputElement).checked).length).toBe(3);
    });
  });

  describe('YAML restore modal', () => {
    it('opens restore modal on button click', async () => {
      render(<BackupRestoreSection isAdmin={true} />);
      fireEvent.click(screen.getByText('Restore from YAML...'));

      expect(screen.getByTestId('backup-restore-modal')).toBeInTheDocument();

      // Let mount-time fetches settle (getExportSections + listSavedBackups).
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    it('closes restore modal', async () => {
      render(<BackupRestoreSection isAdmin={true} />);
      fireEvent.click(screen.getByText('Restore from YAML...'));
      fireEvent.click(screen.getByText('Close Modal'));

      expect(screen.queryByTestId('backup-restore-modal')).not.toBeInTheDocument();

      // Let mount-time fetches settle.
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });
  });

  describe('full backup download', () => {
    it('triggers download on button click', async () => {
      const mockBlob = new Blob(['zip-data'], { type: 'application/zip' });
      const mockResponse = {
        ok: true,
        blob: vi.fn().mockResolvedValue(mockBlob),
        headers: new Headers({
          'Content-Disposition': 'attachment; filename="ecm-backup-2026-01-01.zip"',
        }),
      };
      (globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValue(mockResponse);

      const mockUrl = 'blob:http://test/mock-url';
      globalThis.URL.createObjectURL = vi.fn(() => mockUrl);
      globalThis.URL.revokeObjectURL = vi.fn();

      render(<BackupRestoreSection isAdmin={true} />);
      fireEvent.click(screen.getByText('Download Full Backup'));

      await waitFor(() => {
        expect(globalThis.fetch).toHaveBeenCalledWith('/api/backup/create');
      });

      await waitFor(() => {
        expect(mockSuccess).toHaveBeenCalledWith('Backup downloaded successfully');
      });
    });

    it('shows error on download failure', async () => {
      (globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValue({
        ok: false,
      });

      render(<BackupRestoreSection isAdmin={true} />);
      fireEvent.click(screen.getByText('Download Full Backup'));

      await waitFor(() => {
        expect(mockError).toHaveBeenCalled();
      });
    });
  });

  describe('full zip restore', () => {
    it('shows error when no file selected', async () => {
      render(<BackupRestoreSection isAdmin={true} />);
      fireEvent.click(screen.getByText('Restore'));

      await waitFor(() => {
        expect(mockError).toHaveBeenCalledWith('Please select a backup file', 'No File Selected');
      });
    });

    it('calls restoreBackup on valid file upload', async () => {
      const mockResult = {
        status: 'ok',
        backup_version: '0.15.0',
        backup_date: '2026-01-01T00:00:00Z',
        restored_files: ['settings.json', 'journal.db'],
      };
      vi.mocked(api.restoreBackup).mockResolvedValue(mockResult);

      const reloadMock = vi.fn();
      Object.defineProperty(window, 'location', {
        value: { ...window.location, reload: reloadMock },
        writable: true,
      });

      render(<BackupRestoreSection isAdmin={true} />);

      const file = new File(['zip-content'], 'backup.zip', { type: 'application/zip' });
      const input = document.querySelector('input[type="file"]') as HTMLInputElement;
      Object.defineProperty(input, 'files', { value: [file] });

      fireEvent.click(screen.getByText('Restore'));
      confirmFullRestoreOf('backup.zip');

      await waitFor(() => {
        expect(api.restoreBackup).toHaveBeenCalledWith(file);
      });

      await waitFor(() => {
        expect(mockSuccess).toHaveBeenCalledWith('Restored 2 files from backup');
      });
    });

    it('shows error on restore failure', async () => {
      vi.mocked(api.restoreBackup).mockRejectedValue(new Error('Server error'));

      render(<BackupRestoreSection isAdmin={true} />);

      const file = new File(['zip-content'], 'backup.zip', { type: 'application/zip' });
      const input = document.querySelector('input[type="file"]') as HTMLInputElement;
      Object.defineProperty(input, 'files', { value: [file] });

      fireEvent.click(screen.getByText('Restore'));
      confirmFullRestoreOf('backup.zip');

      await waitFor(() => {
        expect(mockError).toHaveBeenCalledWith('Server error', 'Restore Failed');
      });
    });

    // Bead enhancedchannelmanager-lqfds.1. A failed restore used to reach
    // the operator only as an 8-second toast; QA's screenshot taken after it
    // had gone showed no error anywhere on the page. The reason now stays in
    // the Restore Full Backup card until the next attempt.
    it('keeps a failed restore visible in the Restore Full Backup card', async () => {
      const detail =
        'The backup could not be restored. Nothing was changed: ECM is still running on your previous configuration.';
      vi.mocked(api.restoreBackup).mockRejectedValue(new Error(detail));

      render(<BackupRestoreSection isAdmin={true} />);

      const file = new File(['zip-content'], 'ecm-backup-2026-12-13_201421.zip', { type: 'application/zip' });
      const input = document.querySelector('input[type="file"]') as HTMLInputElement;
      Object.defineProperty(input, 'files', { value: [file] });

      fireEvent.click(screen.getByText('Restore'));
      confirmFullRestoreOf('ecm-backup-2026-12-13_201421.zip');

      const alert = await screen.findByRole('alert');
      const card = alert.closest('.backup-card') as HTMLElement;
      expect(within(card).getByRole('heading', { name: 'Restore Full Backup' })).toBeInTheDocument();
      expect(alert).toHaveTextContent('Restore of ecm-backup-2026-12-13_201421.zip failed');
      expect(alert).toHaveTextContent(detail);
      expect(within(card).queryByText('Restore Complete')).not.toBeInTheDocument();
    });

    it('clears the failure once a later restore succeeds', async () => {
      vi.mocked(api.restoreBackup)
        .mockRejectedValueOnce(new Error('The backup could not be restored.'))
        .mockResolvedValueOnce({
          status: 'ok',
          backup_version: '0.18.2-0224',
          backup_date: '2026-12-15T00:00:00Z',
          restored_files: ['journal.db', 'settings.json'],
        });

      render(<BackupRestoreSection isAdmin={true} />);
      const file = new File(['zip-content'], 'backup.zip', { type: 'application/zip' });
      const input = document.querySelector('input[type="file"]') as HTMLInputElement;
      Object.defineProperty(input, 'files', { value: [file] });

      fireEvent.click(screen.getByText('Restore'));
      confirmFullRestoreOf('backup.zip');
      await screen.findByRole('alert');

      fireEvent.click(screen.getByText('Restore'));
      confirmFullRestoreOf('backup.zip');
      await screen.findByText('Restore Complete');
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    });

    // Bead enhancedchannelmanager-gi4zn. A standard artifact carries no ECM
    // account credentials, so a restore can report success and still leave
    // nobody able to log in until first-run setup runs. The success toast
    // counts FILES and structurally cannot say that; the server's `notices`
    // can, and are worthless if nothing renders them.
    it('surfaces the server notices a restore returns', async () => {
      const notice =
        'This instance has no ECM user account. Create your admin account ' +
        'through first-run setup.';
      vi.mocked(api.restoreBackup).mockResolvedValue({
        status: 'ok',
        backup_version: '0.18.1',
        backup_date: '2026-08-17T00:00:00Z',
        restored_files: ['settings.json', 'journal.db'],
        notices: [notice],
      });

      render(<BackupRestoreSection isAdmin={true} />);
      const file = new File(['zip-content'], 'backup.zip', { type: 'application/zip' });
      const input = document.querySelector('input[type="file"]') as HTMLInputElement;
      Object.defineProperty(input, 'files', { value: [file] });
      fireEvent.click(screen.getByText('Restore'));
      confirmFullRestoreOf('backup.zip');

      await waitFor(() => {
        expect(mockWarning).toHaveBeenCalledWith(notice, 'Account Setup Required');
      });
      expect(await screen.findByText(notice)).toBeInTheDocument();
    });

    // The same restore against a backend that predates the field: `notices` is
    // absent, not empty, and the component must not warn or throw on it.
    it('warns about nothing when the response carries no notices', async () => {
      vi.mocked(api.restoreBackup).mockResolvedValue({
        status: 'ok',
        backup_version: '0.18.1',
        backup_date: '2026-08-17T00:00:00Z',
        restored_files: ['settings.json'],
      });

      render(<BackupRestoreSection isAdmin={true} />);
      const file = new File(['zip-content'], 'backup.zip', { type: 'application/zip' });
      const input = document.querySelector('input[type="file"]') as HTMLInputElement;
      Object.defineProperty(input, 'files', { value: [file] });
      fireEvent.click(screen.getByText('Restore'));
      confirmFullRestoreOf('backup.zip');

      await waitFor(() => {
        expect(mockSuccess).toHaveBeenCalledWith('Restored 1 files from backup');
      });
      expect(mockWarning).not.toHaveBeenCalled();
    });
  });

  describe('restore from saved backup (bead rzhid)', () => {
    const savedZip = {
      filename: 'ecm-backup-2026-01-01_000000.zip',
      size_bytes: 1024,
      created_at: '2026-01-01T00:00:00Z',
      type: 'zip' as const,
    };
    const savedYaml = {
      filename: 'ecm-backup-2026-01-02_000000.yaml',
      size_bytes: 512,
      created_at: '2026-01-02T00:00:00Z',
      type: 'yaml' as const,
    };

    it('shows legacy and DBAS restore buttons only for zip saved backups', async () => {
      vi.mocked(api.listSavedBackups).mockResolvedValue([savedZip, savedYaml]);

      render(<BackupRestoreSection isAdmin={true} />);

      await waitFor(() => {
        expect(screen.getByText(savedZip.filename)).toBeInTheDocument();
      });

      expect(screen.getByLabelText(`Restore as legacy full backup ${savedZip.filename}`)).toBeInTheDocument();
      expect(screen.getByLabelText(`Restore as DBAS backup ${savedZip.filename}`)).toBeInTheDocument();
    });

    it('opens a type-to-confirm dialog for legacy restore and requires exact filename', async () => {
      vi.mocked(api.listSavedBackups).mockResolvedValue([savedZip]);
      const mockResult = {
        status: 'ok',
        filename: savedZip.filename,
        backup_version: '0.15.0',
        backup_date: '2026-01-01T00:00:00Z',
        restored_files: ['settings.json'],
      };
      vi.mocked(api.restoreSavedBackup).mockResolvedValue(mockResult);

      render(<BackupRestoreSection isAdmin={true} />);
      await waitFor(() => screen.getByLabelText(`Restore as legacy full backup ${savedZip.filename}`));

      fireEvent.click(screen.getByLabelText(`Restore as legacy full backup ${savedZip.filename}`));

      const confirmBtn = screen.getByRole('button', { name: 'Restore this backup' });
      expect(confirmBtn).toBeDisabled();
      expect(api.restoreSavedBackup).not.toHaveBeenCalled();

      const input = screen.getByLabelText(/type/i);
      fireEvent.change(input, { target: { value: savedZip.filename } });
      fireEvent.click(confirmBtn);

      await waitFor(() => {
        expect(api.restoreSavedBackup).toHaveBeenCalledWith(savedZip.filename);
      });
    });

    it('keeps a failed legacy restore of a saved backup visible, naming the file (bead lqfds.1)', async () => {
      vi.mocked(api.listSavedBackups).mockResolvedValue([savedZip]);
      const detail = 'The backup could not be restored. Nothing was changed.';
      vi.mocked(api.restoreSavedBackup).mockRejectedValue(new Error(detail));

      render(<BackupRestoreSection isAdmin={true} />);
      await waitFor(() => screen.getByLabelText(`Restore as legacy full backup ${savedZip.filename}`));
      fireEvent.click(screen.getByLabelText(`Restore as legacy full backup ${savedZip.filename}`));
      fireEvent.change(screen.getByLabelText(/type/i), { target: { value: savedZip.filename } });
      fireEvent.click(screen.getByRole('button', { name: 'Restore this backup' }));

      const card = screen.getByRole('heading', { name: 'Saved Backups' }).closest('.backup-card') as HTMLElement;
      const alert = await within(card).findByRole('alert');
      expect(alert).toHaveTextContent(`Restore of ${savedZip.filename} failed`);
      expect(alert).toHaveTextContent(detail);
      // The dialog closes so the reason is not hidden behind it.
      expect(screen.queryByRole('button', { name: 'Restore this backup' })).not.toBeInTheDocument();
    });

    it('cancelling the legacy restore dialog does not call the API', async () => {
      vi.mocked(api.listSavedBackups).mockResolvedValue([savedZip]);

      render(<BackupRestoreSection isAdmin={true} />);
      await waitFor(() => screen.getByLabelText(`Restore as legacy full backup ${savedZip.filename}`));

      fireEvent.click(screen.getByLabelText(`Restore as legacy full backup ${savedZip.filename}`));
      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

      expect(api.restoreSavedBackup).not.toHaveBeenCalled();
      expect(screen.queryByLabelText(/type/i)).not.toBeInTheDocument();
    });

    it('keeps icon ligature text out of the restore opener and names the download by file', async () => {
      vi.mocked(api.listSavedBackups).mockResolvedValue([savedZip]);

      render(<BackupRestoreSection isAdmin={true} />);
      await waitFor(() => screen.getByLabelText(`Restore as DBAS backup ${savedZip.filename}`));

      expect(screen.getByRole('button', { name: 'Restore from artifact...' })).toBeInTheDocument();
      expect(screen.getByRole('link', { name: `Download ${savedZip.filename}` })).toBeInTheDocument();
    });

    it('opens the DBAS-saved restore modal with the clicked filename', async () => {
      vi.mocked(api.listSavedBackups).mockResolvedValue([savedZip]);

      render(<BackupRestoreSection isAdmin={true} />);
      await waitFor(() => screen.getByLabelText(`Restore as DBAS backup ${savedZip.filename}`));

      fireEvent.click(screen.getByLabelText(`Restore as DBAS backup ${savedZip.filename}`));

      expect(screen.getByTestId('dbas-restore-saved-modal')).toHaveTextContent(savedZip.filename);

      fireEvent.click(screen.getByText('Close DBAS Modal'));
      expect(screen.queryByTestId('dbas-restore-saved-modal')).not.toBeInTheDocument();
    });
  });

  describe('backup destination policy (relocated from Security page, bead 09x38.12)', () => {
    it('does not persist on radio click — only on explicit Save', async () => {
      render(<BackupRestoreSection isAdmin={true} />);

      await waitFor(() => {
        expect(screen.getByTestId('outbound-mode-public_only')).toBeInTheDocument();
      });

      fireEvent.click(screen.getByTestId('outbound-mode-public_only'));
      expect(api.saveSecurityMode).not.toHaveBeenCalled();

      fireEvent.click(screen.getByTestId('outbound-policy-save'));
      await waitFor(() => {
        expect(api.saveSecurityMode).toHaveBeenCalledWith('public_only');
      });
    });
  });
});

describe('BackupRestoreSection — scoped destructive confirmations (04c0u.12)', () => {
  const savedZip = {
    filename: 'ecm-backup-2026-01-01_000000.zip',
    size_bytes: 1024,
    created_at: '2026-01-01T00:00:00Z',
    type: 'zip' as const,
  };

  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(api.listSavedBackups).mockResolvedValue([savedZip]);
    vi.mocked(api.deleteSavedBackup).mockResolvedValue(undefined as never);
  });

  it('names the artifact before deleting it, and deletes nothing until confirmed', async () => {
    render(<BackupRestoreSection isAdmin={true} />);
    fireEvent.click(await screen.findByLabelText(`Delete backup ${savedZip.filename}`));

    const dialog = await screen.findByRole('dialog', { name: /delete saved backup/i });
    expect(dialog).toHaveTextContent(savedZip.filename);
    expect(api.deleteSavedBackup).not.toHaveBeenCalled();
  });

  it('deletes the named artifact once its exact filename is typed', async () => {
    render(<BackupRestoreSection isAdmin={true} />);
    fireEvent.click(await screen.findByLabelText(`Delete backup ${savedZip.filename}`));
    await screen.findByRole('dialog', { name: /delete saved backup/i });

    fireEvent.change(screen.getByLabelText(new RegExp(`type ${savedZip.filename} to confirm`, 'i')), {
      target: { value: savedZip.filename },
    });
    fireEvent.click(screen.getByRole('button', { name: /^delete this backup$/i }));

    await waitFor(() => expect(api.deleteSavedBackup).toHaveBeenCalledWith(savedZip.filename));
  });

  it('keeps the artifact when the delete confirmation is cancelled', async () => {
    render(<BackupRestoreSection isAdmin={true} />);
    fireEvent.click(await screen.findByLabelText(`Delete backup ${savedZip.filename}`));
    await screen.findByRole('dialog', { name: /delete saved backup/i });

    fireEvent.click(screen.getByRole('button', { name: /^cancel$/i }));

    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: /delete saved backup/i })).not.toBeInTheDocument(),
    );
    expect(api.deleteSavedBackup).not.toHaveBeenCalled();
  });

  it('names the uploaded file before replacing all ECM state with it', async () => {
    render(<BackupRestoreSection isAdmin={true} />);
    const file = new File(['zip'], 'operator-full-backup.zip', { type: 'application/zip' });
    const input = document.querySelector('input[accept=".zip"]') as HTMLInputElement;
    Object.defineProperty(input, 'files', { value: [file] });

    fireEvent.click(screen.getByText('Restore'));

    const dialog = await screen.findByRole('dialog', { name: /restore full backup/i });
    expect(dialog).toHaveTextContent('operator-full-backup.zip');
    expect(dialog).toHaveTextContent(/replace all current settings/i);
    expect(api.restoreBackup).not.toHaveBeenCalled();
  });
});

describe('BackupRestoreSection — saved-backup row actions name their file', () => {
  const first = {
    filename: 'ecm-backup-2026-01-01_000000.zip',
    size_bytes: 1024,
    created_at: '2026-01-01T00:00:00Z',
    type: 'zip' as const,
  };
  const second = {
    filename: 'ecm-backup-2026-01-02_000000.zip',
    size_bytes: 2048,
    created_at: '2026-01-02T00:00:00Z',
    type: 'zip' as const,
  };

  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(api.listSavedBackups).mockResolvedValue([first, second]);
  });

  it('gives every row action an accessible name that includes its filename', async () => {
    render(<BackupRestoreSection isAdmin={true} />);
    await screen.findByText(first.filename);

    for (const backup of [first, second]) {
      const f = backup.filename;
      expect(screen.getByRole('button', { name: `Restore as legacy full backup ${f}` })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: `Restore as DBAS backup ${f}` })).toBeInTheDocument();
      expect(screen.getByRole('link', { name: `Download ${f}` })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: `Delete backup ${f}` })).toBeInTheDocument();
    }
  });

  it('leaves the visible tooltips unchanged', async () => {
    render(<BackupRestoreSection isAdmin={true} />);
    await screen.findByText(first.filename);

    const button = screen.getByRole('button', { name: `Restore as DBAS backup ${second.filename}` });
    expect(button).toHaveAttribute('title', 'Restore as DBAS backup (v0.18.0+ format, dry-run first)');
    expect(screen.getByRole('button', { name: `Delete backup ${second.filename}` })).toHaveAttribute(
      'title',
      'Delete backup',
    );
  });

  // Bead lqfds.2: the legacy row action restores the format Download Full
  // Backup writes today, so its tooltip no longer calls it pre-v0.18.0.
  it('names the legacy row action by the format Download Full Backup writes (bead lqfds.2)', async () => {
    render(<BackupRestoreSection isAdmin={true} />);
    await screen.findByText(first.filename);

    expect(
      screen.getByRole('button', { name: `Restore as legacy full backup ${second.filename}` }),
    ).toHaveAttribute('title', 'Restore as full backup (the Download Full Backup format, no preview)');
  });

  it('acts on the row whose action was clicked', async () => {
    render(<BackupRestoreSection isAdmin={true} />);
    await screen.findByText(first.filename);

    fireEvent.click(screen.getByRole('button', { name: `Restore as DBAS backup ${second.filename}` }));

    expect(screen.getByTestId('dbas-restore-saved-modal')).toHaveTextContent(second.filename);
  });

  it('keeps icon names out of the section buttons', async () => {
    render(<BackupRestoreSection isAdmin={true} />);
    await screen.findByText(first.filename);

    expect(screen.getByRole('button', { name: /^Export YAML/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Restore from YAML...' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Download Full Backup' })).toBeInTheDocument();
  });
});

describe('BackupRestoreSection — saved-backup download checks the server first (bead iyl5r)', () => {
  const zip = {
    filename: 'ecm-backup-2026-01-01_000000.zip',
    size_bytes: 1024,
    created_at: '2026-01-01T00:00:00Z',
    type: 'zip' as const,
  };

  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(api.listSavedBackups).mockResolvedValue([zip]);
    vi.mocked(api.getSavedBackupDownloadUrl).mockImplementation((f: string) => `/api/backup/saved/${f}`);
  });

  it('shows the server message and starts no download when the download is refused', async () => {
    vi.mocked(api.checkSavedBackupDownload).mockRejectedValue(
      new Error(`'${zip.filename}' in the backups folder is a symbolic link, not a saved backup file. Nothing was downloaded.`),
    );
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    render(<BackupRestoreSection isAdmin={true} />);
    fireEvent.click(await screen.findByRole('link', { name: `Download ${zip.filename}` }));

    await waitFor(() => expect(mockError).toHaveBeenCalledWith(
      expect.stringContaining('is a symbolic link'), 'Download Failed',
    ));
    expect(api.checkSavedBackupDownload).toHaveBeenCalledWith(zip.filename);
    expect(click).not.toHaveBeenCalled();
    click.mockRestore();
  });

  it('starts the browser download once the server accepts it', async () => {
    vi.mocked(api.checkSavedBackupDownload).mockResolvedValue(undefined);
    const hrefs: string[] = [];
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      hrefs.push(this.getAttribute('href') ?? '');
    });
    render(<BackupRestoreSection isAdmin={true} />);
    fireEvent.click(await screen.findByRole('link', { name: `Download ${zip.filename}` }));

    await waitFor(() => expect(hrefs).toEqual([`/api/backup/saved/${zip.filename}`]));
    expect(mockError).not.toHaveBeenCalledWith(expect.anything(), 'Download Failed');
    click.mockRestore();
  });
});

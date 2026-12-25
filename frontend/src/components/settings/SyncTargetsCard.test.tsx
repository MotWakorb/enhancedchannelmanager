/**
 * Tests for the Cross-Instance Sync card (epic i39wu / bead nnl9s).
 *
 * Contracts under test:
 *   - Lists configured sync targets with a tri-state status badge derived from
 *     `last_outcome` plus the "last synced" timestamp.
 *   - The add-target form calls createSyncTarget with the entered fields.
 *   - The enable/disable toggle (the KILL SWITCH) calls updateSyncTarget with
 *     the flipped `enabled` value.
 *   - The logo-replication toggle (bead …-8gnik) calls updateSyncTarget with the
 *     flipped `sync_logos` value, reflects the target's stored value, and is
 *     never set implicitly by the create form — which is what lets the BACKEND
 *     own the default (ON since bead 2yq19).
 *   - Delete asks in a dialog that names the target and states the
 *     consequence, then calls deleteSyncTarget; Cancel and Escape send nothing.
 *   - Apply is a typed confirmation: the operator types the target's name.
 *   - "Sync now" runs a DRY-RUN preview — runTask(`dbas_sync_${id}`, undefined,
 *     { sync_target_id, confirm_apply: false }) — and only an explicit Apply
 *     runs with confirm_apply: true. The task id is PER TARGET (7ipq2.3 /
 *     ADR-013 S6): distinct targets sync concurrently; the backend refuses a
 *     second run against the same target.
 *   - The load-bearing operator copy (one-way overwrite + provider credentials
 *     ARE sent every cycle) is present in the card (ADR-013 amendment (b)).
 *   - The Schedules Direct password field appears ONLY when this instance has a
 *     Schedules Direct EPG source, and is carried on create.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';

vi.mock('../../services/api', () => ({
  listSyncTargets: vi.fn(),
  createSyncTarget: vi.fn(),
  updateSyncTarget: vi.fn(),
  deleteSyncTarget: vi.fn(),
  getSyncSourceCredentialNeeds: vi.fn(),
  runTask: vi.fn(),
}));

const notify = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };
vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => notify,
}));

import * as api from '../../services/api';
import { SyncTargetsCard } from './SyncTargetsCard';

type Mock = ReturnType<typeof vi.fn>;

const TARGET: api.SyncTarget = {
  id: 7,
  name: 'Living Room B',
  base_url: 'https://b.example.com',
  credentials: { username: '***user' },
  enabled: true,
  insecure: false,
  fuzzy_stream_matching: false,
  sync_logos: false,
  logo_sync_interval_hours: 24,
  core_settings_excluded: [],
  has_schedules_direct_password: false,
  credential_version: 1,
  last_full_sync_at: '2026-06-18T12:00:00Z',
  last_outcome: 'success',
};

function mockTargets(targets: api.SyncTarget[]) {
  (api.listSyncTargets as Mock).mockResolvedValue(targets);
}

async function renderCard(
  targets: api.SyncTarget[] = [TARGET],
  needsSd = false,
) {
  mockTargets(targets);
  (api.getSyncSourceCredentialNeeds as Mock).mockResolvedValue({
    needs_schedules_direct_password: needsSd,
    schedules_direct_sources: needsSd ? ['SD Lineup'] : [],
  });
  render(<SyncTargetsCard />);
  // Wait for the initial list load to settle.
  await waitFor(() => expect(api.listSyncTargets).toHaveBeenCalled());
}

describe('SyncTargetsCard', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // Default confirm to true so delete proceeds unless a test overrides it.
    vi.spyOn(window, 'confirm').mockReturnValue(true);
  });

  it('renders the one-way + credentials-are-sent operator copy', async () => {
    // AMENDED 2026-08-22: this asserted "credentials are not synced". Bead
    // msqf7's defect was ECM claiming credentials were stripped while sending
    // them, so this copy has to change in the same commit as the behaviour —
    // the assertion is the gate on that, not decoration.
    await renderCard([]);
    expect(screen.getByText(/managed replica/i)).toBeInTheDocument();
    expect(screen.getByText(/overwritten by/i)).toBeInTheDocument();
    expect(
      screen.getByText(/provider credentials are sent on every sync/i),
    ).toBeInTheDocument();
    // And the copy states the cost, not only the convenience.
    expect(
      screen.getByTestId('stc-credentials-banner').textContent,
    ).toMatch(/in clear/i);
    // The claim it replaced must be gone, not merely outweighed.
    expect(screen.queryByText(/credentials are not synced/i)).toBeNull();
  });

  it('asks for a Schedules Direct password only when a source needs one', async () => {
    await renderCard([], false);
    fireEvent.click(await screen.findByRole('button', { name: /add sync target/i }));
    expect(screen.queryByTestId('stc-sd-password-field')).toBeNull();
  });

  it('shows the Schedules Direct field and carries it on create', async () => {
    (api.createSyncTarget as Mock).mockResolvedValue({ ...TARGET, id: 9 });
    await renderCard([], true);
    fireEvent.click(await screen.findByRole('button', { name: /add sync target/i }));

    const field = await screen.findByTestId('stc-sd-password-field');
    expect(field).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/^name$/i), {
      target: { value: 'New B' },
    });
    fireEvent.change(screen.getByLabelText(/base url/i), {
      target: { value: 'https://b2.example.com' },
    });
    fireEvent.change(screen.getByLabelText(/^schedules direct password$/i), {
      target: { value: 'sd-secret' },
    });
    fireEvent.click(screen.getByRole('button', { name: /create target/i }));

    await waitFor(() => expect(api.createSyncTarget).toHaveBeenCalled());
    expect((api.createSyncTarget as Mock).mock.calls[0][0]).toMatchObject({
      schedules_direct_password: 'sd-secret',
    });
  });

  it('badges a target that already has a stored Schedules Direct password', async () => {
    await renderCard([{ ...TARGET, has_schedules_direct_password: true }]);
    expect(
      await screen.findByTestId('sync-target-sd-password-7'),
    ).toBeInTheDocument();
  });

  it('lists configured targets with a tri-state status badge', async () => {
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    const badge = screen.getByTestId('sync-target-status-7');
    expect(badge).toHaveTextContent(/success/i);
  });

  it('add-target form calls createSyncTarget with entered fields', async () => {
    (api.createSyncTarget as Mock).mockResolvedValue({ ...TARGET, id: 8, name: 'New B' });
    await renderCard([]);

    // Wait for the async list-load to settle before interacting (the add button
    // + form only render once the loading state clears).
    fireEvent.click(await screen.findByRole('button', { name: /add sync target/i }));

    fireEvent.change(await screen.findByLabelText(/^name/i), { target: { value: 'New B' } });
    fireEvent.change(screen.getByLabelText(/base url/i), {
      target: { value: 'https://new-b.example.com' },
    });
    fireEvent.change(screen.getByLabelText(/username/i), { target: { value: 'admin' } });
    fireEvent.change(screen.getByLabelText(/password/i), { target: { value: 'secret' } });

    // The button's accessible name includes the leading material-icon ligature
    // ("add Create target"), so match on the label substring, not an anchor.
    fireEvent.click(screen.getByRole('button', { name: /create target/i }));

    await waitFor(() => expect(api.createSyncTarget).toHaveBeenCalledTimes(1));
    expect(api.createSyncTarget).toHaveBeenCalledWith(
      expect.objectContaining({
        name: 'New B',
        base_url: 'https://new-b.example.com',
        credentials: { username: 'admin', password: 'secret' },
      }),
    );
  });

  it('enable/disable toggle (kill switch) calls updateSyncTarget with flipped enabled', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET, enabled: false });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-toggle-7'));

    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
    expect(api.updateSyncTarget).toHaveBeenCalledWith(7, { enabled: false });
  });

  it('delete asks in a named dialog that states the consequence, then calls deleteSyncTarget', async () => {
    // Bead hjtln.7: the delete answers 200 with journalRowsUnwritten.
    (api.deleteSyncTarget as Mock).mockResolvedValue({ journalRowsUnwritten: 0 });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-delete-7'));

    expect(window.confirm).not.toHaveBeenCalled();
    const dialog = screen.getByRole('dialog', { name: 'Delete Sync Target' });
    expect(dialog).toHaveAccessibleDescription(/Living Room B/);
    expect(dialog).toHaveAccessibleDescription(/stops syncing/i);
    expect(dialog).toHaveAccessibleDescription(/does not undo/i);
    expect(api.deleteSyncTarget).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete sync target' }));
    await waitFor(() => expect(api.deleteSyncTarget).toHaveBeenCalledWith(7));
    expect(api.deleteSyncTarget).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: 'Delete Sync Target' })).not.toBeInTheDocument(),
    );
  });

  it.each(['Cancel', 'Escape'])('does NOT delete when the dialog is dismissed with %s', async (how) => {
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-delete-7'));
    const dialog = screen.getByRole('dialog', { name: 'Delete Sync Target' });
    if (how === 'Cancel') fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    else fireEvent.keyDown(document, { key: 'Escape' });

    expect(screen.queryByRole('dialog', { name: 'Delete Sync Target' })).not.toBeInTheDocument();
    expect(api.deleteSyncTarget).not.toHaveBeenCalled();
  });

  it('"Sync now" runs a DRY-RUN preview (confirm_apply: false)', async () => {
    (api.runTask as Mock).mockResolvedValue({ success: true, message: 'preview ok' });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-preview-7'));

    await waitFor(() => expect(api.runTask).toHaveBeenCalledTimes(1));
    expect(api.runTask).toHaveBeenCalledWith('dbas_sync_7', undefined, {
      sync_target_id: 7,
      confirm_apply: false,
    });
  });

  it('a preview that could not read the destination does NOT offer Apply', async () => {
    // Bead …-jqfxm: the backend fails a preview it could not read B for. The
    // card must keep the Apply affordance hidden — offering it is what turned a
    // false-green preview into an operator overwriting a destination nobody had
    // reached — and must show the sentence, not the machine code.
    (api.runTask as Mock).mockResolvedValue({
      success: false,
      error: 'SYNC_DESTINATION_UNREADABLE',
      message:
        'Cross-instance sync preview could not read the destination it ' +
        'describes — authentication to the destination was rejected (HTTP 401).',
    });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-preview-7'));

    await waitFor(() => expect(api.runTask).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(notify.error).toHaveBeenCalled());
    expect(screen.queryByTestId('sync-target-apply-7')).not.toBeInTheDocument();
    expect(notify.error).toHaveBeenCalledWith(
      expect.stringContaining('could not read the destination'),
      'Sync Preview (dry run)',
    );
  });

  it('a preview refused at pre-flight does NOT offer Apply', async () => {
    // Bead lfv4g: the backend used to report this preview as success=true with
    // "would create 0", so the card unlocked Apply for a plan nobody checked.
    // It now fails with SYNC_PREFLIGHT_REFUSED; the card shows the sentence.
    (api.runTask as Mock).mockResolvedValue({
      success: false,
      error: 'SYNC_PREFLIGHT_REFUSED',
      message:
        'Cross-instance sync preview was not run because pre-flight refused the plan: ' +
        "Duplicate channel_group name in archive: 'News'. Nothing was changed and no counts are reported.",
    });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-preview-7'));

    await waitFor(() => expect(notify.error).toHaveBeenCalled());
    expect(notify.success).not.toHaveBeenCalled();
    expect(screen.queryByTestId('sync-target-apply-7')).not.toBeInTheDocument();
    expect(notify.error).toHaveBeenCalledWith(
      expect.stringContaining('pre-flight refused the plan'),
      'Sync Preview (dry run)',
    );
  });

  it('a failed preview revokes Apply from an earlier successful preview', async () => {
    (api.runTask as Mock)
      .mockResolvedValueOnce({ success: true, message: 'preview ok' })
      .mockResolvedValueOnce({
        success: false,
        error: 'SYNC_DESTINATION_UNREADABLE',
        message: 'Cross-instance sync preview could not read the destination.',
      });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-preview-7'));
    expect(await screen.findByTestId('sync-target-apply-7')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('sync-target-preview-7'));

    await waitFor(() => expect(api.runTask).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(screen.queryByTestId('sync-target-apply-7')).not.toBeInTheDocument(),
    );
  });

  it('Apply (after preview) runs with confirm_apply: true', async () => {
    (api.runTask as Mock).mockResolvedValue({ success: true, message: 'preview ok' });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    // Run the preview first to surface the Apply affordance.
    fireEvent.click(screen.getByTestId('sync-target-preview-7'));
    await waitFor(() => expect(api.runTask).toHaveBeenCalledTimes(1));

    const applyBtn = await screen.findByTestId('sync-target-apply-7');
    fireEvent.click(applyBtn);

    // Apply is a typed confirmation scoped to the target: type its name.
    expect(window.confirm).not.toHaveBeenCalled();
    const dialog = screen.getByRole('dialog', { name: 'Apply Sync' });
    expect(dialog).toHaveAccessibleDescription(/Living Room B/);
    expect(dialog).toHaveAccessibleDescription(/credentials/i);
    const confirmButton = within(dialog).getByRole('button', { name: 'Apply sync' });
    const input = within(dialog).getByLabelText(/Type .* to confirm/);
    fireEvent.change(input, { target: { value: 'Living Room' } });
    expect(confirmButton).toBeDisabled();
    fireEvent.click(confirmButton);
    expect(api.runTask).toHaveBeenCalledTimes(1);

    fireEvent.change(input, { target: { value: 'Living Room B' } });
    fireEvent.click(confirmButton);
    await waitFor(() => expect(api.runTask).toHaveBeenCalledTimes(2));
    expect(api.runTask).toHaveBeenLastCalledWith('dbas_sync_7', undefined, {
      sync_target_id: 7,
      confirm_apply: true,
    });
  });

  it('Apply sends nothing when its typed confirmation is cancelled', async () => {
    (api.runTask as Mock).mockResolvedValue({ success: true, message: 'preview ok' });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sync-target-preview-7'));
    fireEvent.click(await screen.findByTestId('sync-target-apply-7'));

    const dialog = screen.getByRole('dialog', { name: 'Apply Sync' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByRole('dialog', { name: 'Apply Sync' })).not.toBeInTheDocument();
    expect(api.runTask).toHaveBeenCalledTimes(1);
    expect(api.runTask).not.toHaveBeenCalledWith('dbas_sync_7', undefined, expect.objectContaining({ confirm_apply: true }));
  });

  it.each(['name', 'base URL', 'credentials', 'authentication', 'TLS', 'Schedules Direct password'])(
    'saving an edit to %s revokes only that target preview until a new preview succeeds',
    async (field) => {
      const otherTarget = { ...TARGET, id: 9, name: 'Bedroom B' };
      let resolveUpdate!: (target: api.SyncTarget) => void;
      (api.updateSyncTarget as Mock).mockReturnValueOnce(new Promise((resolve) => {
        resolveUpdate = resolve;
      }));
      (api.runTask as Mock).mockResolvedValue({ success: true });
      await renderCard([TARGET, otherTarget], true);
      fireEvent.click(await screen.findByTestId('sync-target-preview-7'));
      expect(await screen.findByTestId('sync-target-apply-7')).toBeEnabled();
      fireEvent.click(screen.getByTestId('sync-target-preview-9'));
      expect(await screen.findByTestId('sync-target-apply-9')).toBeEnabled();

      fireEvent.click(screen.getByTestId('sync-target-edit-7'));
      switch (field) {
        case 'name':
          fireEvent.change(screen.getByLabelText(/^name$/i), { target: { value: 'Renamed B' } });
          break;
        case 'base URL':
          // Not a new destination: any other path, host, port or user name
          // needs the credentials again (bead ev1y8).
          fireEvent.change(screen.getByLabelText(/base url/i), {
            target: { value: 'HTTPS://B.example.com/' },
          });
          break;
        case 'credentials':
          fireEvent.change(screen.getByLabelText(/^username$/i), { target: { value: 'admin' } });
          fireEvent.change(screen.getByLabelText(/^password$/i), { target: { value: 'new-secret' } });
          break;
        case 'authentication':
          fireEvent.change(screen.getByLabelText(/authentication/i), { target: { value: 'api_key' } });
          fireEvent.change(screen.getByLabelText(/api key/i), { target: { value: 'new-key' } });
          break;
        case 'TLS':
          fireEvent.click(screen.getByRole('checkbox'));
          break;
        case 'Schedules Direct password':
          fireEvent.change(screen.getByLabelText(/^schedules direct password$/i), {
            target: { value: 'new-sd-secret' },
          });
          break;
      }
      fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

      expect(api.updateSyncTarget).toHaveBeenCalledTimes(1);
      expect(screen.queryByTestId('sync-target-apply-7')).not.toBeInTheDocument();
      expect(screen.getByTestId('sync-target-preview-7')).toBeDisabled();
      expect(screen.getByTestId('sync-target-apply-9')).toBeEnabled();

      const updated = { ...TARGET, ...(api.updateSyncTarget as Mock).mock.calls[0][1] };
      mockTargets([updated, otherTarget]);
      resolveUpdate(updated);
      await waitFor(() => expect(screen.queryByLabelText(/base url/i)).not.toBeInTheDocument());
      expect(await screen.findByTestId('sync-target-preview-7')).toBeEnabled();
      expect(screen.queryByTestId('sync-target-apply-7')).not.toBeInTheDocument();
      expect(screen.getByTestId('sync-target-apply-9')).toBeEnabled();

      (api.runTask as Mock).mockResolvedValueOnce({ success: false, message: 'Preview failed' });
      fireEvent.click(screen.getByTestId('sync-target-preview-7'));
      await waitFor(() => expect(notify.error).toHaveBeenCalledWith('Preview failed', 'Sync Preview (dry run)'));
      expect(screen.queryByTestId('sync-target-apply-7')).not.toBeInTheDocument();
      fireEvent.click(screen.getByTestId('sync-target-preview-7'));
      expect(await screen.findByTestId('sync-target-apply-7')).toBeEnabled();
      expect(api.runTask).toHaveBeenCalledTimes(4);
      expect(api.runTask).toHaveBeenLastCalledWith('dbas_sync_7', undefined, {
        sync_target_id: 7,
        confirm_apply: false,
      });
    },
  );

  it('waits for a preview started with the edit form open before allowing Save', async () => {
    let resolvePreview!: (result: { success: boolean }) => void;
    (api.runTask as Mock).mockReturnValueOnce(new Promise((resolve) => {
      resolvePreview = resolve;
    }));
    (api.updateSyncTarget as Mock).mockResolvedValue(TARGET);
    await renderCard();
    fireEvent.click(await screen.findByTestId('sync-target-edit-7'));
    fireEvent.change(screen.getByLabelText(/base url/i), {
      target: { value: 'HTTPS://B.example.com/' },
    });
    fireEvent.click(screen.getByTestId('sync-target-preview-7'));

    const save = screen.getByRole('button', { name: /save changes/i });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(api.updateSyncTarget).not.toHaveBeenCalled();
    resolvePreview({ success: true });
    await waitFor(() => expect(save).toBeEnabled());
    expect(screen.getByTestId('sync-target-apply-7')).toBeInTheDocument();
    fireEvent.click(save);
    await waitFor(() => expect(screen.queryByLabelText(/base url/i)).not.toBeInTheDocument());
    expect(await screen.findByTestId('sync-target-preview-7')).toBeEnabled();
    expect(screen.queryByTestId('sync-target-apply-7')).not.toBeInTheDocument();
  });

  it('keeps the preview authorization when an edit is cancelled without saving', async () => {
    (api.runTask as Mock).mockResolvedValue({ success: true });
    await renderCard();
    fireEvent.click(await screen.findByTestId('sync-target-preview-7'));
    expect(await screen.findByTestId('sync-target-apply-7')).toBeEnabled();
    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(screen.getByLabelText(/base url/i), {
      target: { value: 'https://discarded.example.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: /^cancel$/i }));
    expect(screen.getByTestId('sync-target-apply-7')).toBeEnabled();
    expect(api.updateSyncTarget).not.toHaveBeenCalled();
  });

  it('does not restore stale Apply authorization when saving an edit fails', async () => {
    (api.runTask as Mock).mockResolvedValue({ success: true });
    (api.updateSyncTarget as Mock).mockRejectedValueOnce(new Error('Connection lost'));
    await renderCard();
    fireEvent.click(await screen.findByTestId('sync-target-preview-7'));
    expect(await screen.findByTestId('sync-target-apply-7')).toBeEnabled();
    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(screen.getByLabelText(/base url/i), {
      target: { value: 'HTTPS://B.example.com/' },
    });
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));
    await waitFor(() => expect(notify.error).toHaveBeenCalledWith('Connection lost', 'Cross-Instance Sync'));
    expect(screen.getByRole('button', { name: /save changes/i })).toBeEnabled();
    expect(screen.queryByTestId('sync-target-apply-7')).not.toBeInTheDocument();
  });

  it('shows the insecure-TLS warning badge when a target has insecure=true (nngkg)', async () => {
    await renderCard([{ ...TARGET, insecure: true }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    const badge = screen.getByTestId('sync-target-insecure-7');
    expect(badge).toBeInTheDocument();
    // Plain-language copy — no "TLS"/"SSRF" jargon required to convey the risk.
    expect(badge).toHaveTextContent(/certificate check off/i);
  });

  it('does NOT show the insecure badge for a secure target', async () => {
    await renderCard([{ ...TARGET, insecure: false }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    expect(screen.queryByTestId('sync-target-insecure-7')).not.toBeInTheDocument();
  });

  it('a disabled target shows the kill-switch state', async () => {
    await renderCard([{ ...TARGET, enabled: false }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    const row = screen.getByTestId('sync-target-row-7');
    expect(within(row).getByTestId('sync-target-toggle-7')).toHaveAttribute(
      'aria-pressed',
      'false',
    );
  });
  // -------------------------------------------------------------------------
  // Logo replication opt-in (bead …-8gnik).
  //
  // `sync_logos` had no UI at all: the only ways to turn logo replication on
  // were PUT /api/sync-targets/{id} or the MCP tool, and the operator guide
  // said so in as many words. The toggle below is that missing control.
  //
  // The DEFAULT moved to ON in bead …-2yq19, and it moved in the BACKEND. This
  // card's create form omits `sync_logos` entirely, which is exactly what makes
  // that possible — see the create-path test at the end of this block.
  // -------------------------------------------------------------------------

  it('logo toggle calls updateSyncTarget with the flipped sync_logos (off -> on)', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET, sync_logos: true });
    await renderCard([{ ...TARGET, sync_logos: false }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-logos-7'));

    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
    expect(api.updateSyncTarget).toHaveBeenCalledWith(7, { sync_logos: true });
  });

  it('logo toggle turns replication back OFF (on -> off)', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET, sync_logos: false });
    await renderCard([{ ...TARGET, sync_logos: true }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-logos-7'));

    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
    expect(api.updateSyncTarget).toHaveBeenCalledWith(7, { sync_logos: false });
  });

  it('logo toggle reflects the stored sync_logos value', async () => {
    await renderCard([{ ...TARGET, sync_logos: true }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    expect(screen.getByTestId('sync-target-logos-7')).toHaveAttribute('aria-pressed', 'true');
  });

  it('logo toggle reads OFF for a target with logo replication disabled', async () => {
    await renderCard([{ ...TARGET, sync_logos: false }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    const toggle = screen.getByTestId('sync-target-logos-7');
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
    expect(toggle).toHaveTextContent(/logos off/i);
  });

  it('creating a target lets the BACKEND decide logo replication (bead …-2yq19)', async () => {
    (api.createSyncTarget as Mock).mockResolvedValue({ ...TARGET, id: 8, name: 'New B' });
    await renderCard([]);

    fireEvent.click(await screen.findByRole('button', { name: /add sync target/i }));
    fireEvent.change(await screen.findByLabelText(/^name/i), { target: { value: 'New B' } });
    fireEvent.change(screen.getByLabelText(/base url/i), {
      target: { value: 'https://new-b.example.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: /create target/i }));

    await waitFor(() => expect(api.createSyncTarget).toHaveBeenCalledTimes(1));
    // The create path must not carry `sync_logos` AT ALL, in either direction.
    // This used to assert `payload.sync_logos ?? false === false`, which passed
    // both on omission and on an explicit `false` — indistinguishable, and only
    // one of them is right now that the backend default is ON. An explicit
    // `false` here would silently re-impose the old default from the client and
    // hand every new replica a lineup with no artwork, which is the failure
    // epic f5a5j is named for. Omission is the assertion.
    const payload = (api.createSyncTarget as Mock).mock.calls[0][0];
    expect('sync_logos' in payload).toBe(false);
  });

  // -------------------------------------------------------------------------
  // Per-target in-flight state (PR #752 review, Warn).
  //
  // With per-target sync tasks, two targets can legitimately be syncing at
  // once. A single scalar `busyId` cannot represent that: starting B
  // overwrites A's in-flight marker, and B finishing CLEARS it entirely — so
  // A's row re-enables while A's request is still outstanding, and the next
  // click produces an avoidable ALREADY_RUNNING error from the backend.
  // -------------------------------------------------------------------------

  it('keeps target A busy while target B runs and finishes (two in flight)', async () => {
    const TARGET_B: api.SyncTarget = { ...TARGET, id: 9, name: 'Bedroom B' };

    // Deferred promises so both runs can be in flight simultaneously.
    let resolveA!: (v: unknown) => void;
    let resolveB!: (v: unknown) => void;
    const runA = new Promise((res) => {
      resolveA = res;
    });
    const runB = new Promise((res) => {
      resolveB = res;
    });
    (api.runTask as Mock).mockImplementation((taskId: string) =>
      taskId === 'dbas_sync_7' ? runA : runB,
    );

    await renderCard([TARGET, TARGET_B]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    // Start A, then B — both now in flight.
    fireEvent.click(screen.getByTestId('sync-target-preview-7'));
    await waitFor(() => expect(screen.getByTestId('sync-target-preview-7')).toBeDisabled());
    fireEvent.click(screen.getByTestId('sync-target-preview-9'));
    await waitFor(() => expect(screen.getByTestId('sync-target-preview-9')).toBeDisabled());

    // Starting B must not have released A.
    expect(screen.getByTestId('sync-target-preview-7')).toBeDisabled();

    // Finish B only. A is STILL running, so A's row must stay disabled —
    // this is the regression: a scalar busyId clears here and re-enables A.
    resolveB({ success: true, message: 'preview ok' });
    await waitFor(() => expect(screen.getByTestId('sync-target-preview-9')).toBeEnabled());
    expect(screen.getByTestId('sync-target-preview-7')).toBeDisabled();

    // Finishing A releases only A.
    resolveA({ success: true, message: 'preview ok' });
    await waitFor(() => expect(screen.getByTestId('sync-target-preview-7')).toBeEnabled());
  });

  it('a failed run on one target does not release another in-flight target', async () => {
    const TARGET_B: api.SyncTarget = { ...TARGET, id: 9, name: 'Bedroom B' };

    let resolveA!: (v: unknown) => void;
    let rejectB!: (e: unknown) => void;
    const runA = new Promise((res) => {
      resolveA = res;
    });
    const runB = new Promise((_res, rej) => {
      rejectB = rej;
    });
    (api.runTask as Mock).mockImplementation((taskId: string) =>
      taskId === 'dbas_sync_7' ? runA : runB,
    );

    await renderCard([TARGET, TARGET_B]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-preview-7'));
    await waitFor(() => expect(screen.getByTestId('sync-target-preview-7')).toBeDisabled());
    fireEvent.click(screen.getByTestId('sync-target-preview-9'));
    await waitFor(() => expect(screen.getByTestId('sync-target-preview-9')).toBeDisabled());

    rejectB(new Error('B unreachable'));
    await waitFor(() => expect(screen.getByTestId('sync-target-preview-9')).toBeEnabled());
    expect(screen.getByTestId('sync-target-preview-7')).toBeDisabled();

    resolveA({ success: true, message: 'preview ok' });
    await waitFor(() => expect(screen.getByTestId('sync-target-preview-7')).toBeEnabled());
  });
  // -------------------------------------------------------------------------
  // Correcting a target in place (bead …-a3lby).
  //
  // Every field the create form sets — name, base URL, credentials, the
  // insecure-TLS opt-out — was WRITE-ONCE in the UI: the only way to fix a
  // mistyped character was delete-and-recreate, which resets `sync_logos` to
  // its default OFF (bead …-8gnik shipped that control) and hands the
  // replacement the deleted target's execution history, because that history is
  // keyed on a REUSABLE target id (bead …-5dp92).
  //
  // `PUT /api/sync-targets/{id}` already accepted all of them and the api.ts
  // client already exposed them; only the affordance was missing.
  //
  // THE INVARIANT (the specification; base URL and credentials are examples of
  // it): any sync-target field an operator can set at creation can be corrected
  // afterwards without destroying the target — and correcting one must not
  // disturb the settings the operator set elsewhere.
  // -------------------------------------------------------------------------

  it('Edit opens the form prefilled with the target as it stands', async () => {
    await renderCard([{ ...TARGET, insecure: true }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-edit-7'));

    expect(await screen.findByLabelText(/^name/i)).toHaveValue('Living Room B');
    expect(screen.getByLabelText(/base url/i)).toHaveValue('https://b.example.com');
    expect(screen.getByRole('checkbox')).toBeChecked();
  });

  it('never prefills the credential inputs with the masked stored value', async () => {
    // The read shape masks credentials to last-4 (`***user`). Putting that in
    // the box invites the operator to "keep" a value that is not the secret.
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-edit-7'));

    expect(await screen.findByLabelText(/username/i)).toHaveValue('');
    expect(screen.getByLabelText(/password/i)).toHaveValue('');
  });

  it('corrects the base URL WITHOUT touching sync_logos, enabled or the credentials', async () => {
    // The whole point of the bead: a typo fix must not cost the operator their
    // logo choice, their kill-switch state, or their stored secret. A PUT is
    // partial, so the payload carries ONLY what the form edits. The fix keeps
    // the destination (case and a trailing slash only): any other path, host,
    // port or user name needs the credentials again (bead ev1y8, covered below).
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET });
    await renderCard([{ ...TARGET, sync_logos: true, enabled: false }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(await screen.findByLabelText(/base url/i), {
      target: { value: 'HTTPS://B.example.com/' },
    });
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
    const [id, payload] = (api.updateSyncTarget as Mock).mock.calls[0];
    expect(id).toBe(7);
    expect(payload).toEqual({
      name: 'Living Room B',
      base_url: 'HTTPS://B.example.com/',
      insecure: false,
    });
    // Explicit, because omission is the mechanism: naming any of these would
    // overwrite state the operator set on the row, not correct the typo.
    expect(payload).not.toHaveProperty('sync_logos');
    expect(payload).not.toHaveProperty('enabled');
    expect(payload).not.toHaveProperty('credentials');
  });

  it('sends the new credentials when they are entered in full', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(await screen.findByLabelText(/username/i), { target: { value: 'admin' } });
    fireEvent.change(screen.getByLabelText(/password/i), { target: { value: 'corrected' } });
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
    expect(api.updateSyncTarget).toHaveBeenCalledWith(
      7,
      expect.objectContaining({ credentials: { username: 'admin', password: 'corrected' } }),
    );
  });

  it('refuses a HALF-entered credential rather than erasing the other half', async () => {
    // The backend REPLACES the whole credentials dict — it does not merge — and
    // ECM cannot read the stored secret back to fill the gap. Sending
    // `{username: '', password: 'x'}` would blank the username. Refuse instead.
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(await screen.findByLabelText(/password/i), { target: { value: 'only-this' } });
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(notify.error).toHaveBeenCalled());
    expect(api.updateSyncTarget).not.toHaveBeenCalled();
  });

  it('refuses a switch to API key with no key entered', async () => {
    // Changing the auth MODE changes the shape of the credentials dict, so the
    // stored username/password cannot be carried over — the new secret is
    // mandatory, and silently keeping the old shape would be a lie.
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(await screen.findByLabelText(/authentication/i), {
      target: { value: 'api_key' },
    });
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(notify.error).toHaveBeenCalled());
    expect(api.updateSyncTarget).not.toHaveBeenCalled();
  });

  it('prefills the auth mode from the stored credential shape (api_key)', async () => {
    await renderCard([{ ...TARGET, credentials: { api_key: '***key1' } }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-edit-7'));

    expect(await screen.findByLabelText(/authentication/i)).toHaveValue('api_key');
    expect(screen.getByLabelText(/api key/i)).toHaveValue('');
  });

  it('Cancel closes the edit form and writes nothing', async () => {
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(await screen.findByLabelText(/^name/i), { target: { value: 'Discarded' } });
    fireEvent.click(screen.getByRole('button', { name: /^cancel$/i }));

    await waitFor(() => expect(screen.queryByLabelText(/base url/i)).not.toBeInTheDocument());
    expect(api.updateSyncTarget).not.toHaveBeenCalled();
  });

  it('Add still creates — the shared form did not turn creates into updates', async () => {
    (api.createSyncTarget as Mock).mockResolvedValue({ ...TARGET, id: 8, name: 'New B' });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByRole('button', { name: /add sync target/i }));
    fireEvent.change(await screen.findByLabelText(/^name/i), { target: { value: 'New B' } });
    fireEvent.change(screen.getByLabelText(/base url/i), {
      target: { value: 'https://new-b.example.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: /create target/i }));

    await waitFor(() => expect(api.createSyncTarget).toHaveBeenCalledTimes(1));
    expect(api.updateSyncTarget).not.toHaveBeenCalled();
  });

  it('says plainly that a blank credential box keeps the stored secret', async () => {
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('sync-target-edit-7'));

    expect(await screen.findByTestId('stc-credentials-hint')).toHaveTextContent(
      /leave .*blank to keep the stored credentials/i,
    );
  });

  // -------------------------------------------------------------------------
  // A new base URL needs the secrets again (bead ev1y8).
  //
  // The backend refuses a base URL that moves to another host, port or
  // userinfo unless the same request carries the replica credentials and any
  // stored Schedules Direct password, because otherwise the next sync would
  // send the stored ones to the new address. The form asks first, the way the
  // Settings page asks for a media server's key (bead ivxuv).
  // -------------------------------------------------------------------------

  async function editBaseUrl(target: api.SyncTarget, baseUrl: string, needsSd = false) {
    await renderCard([target], needsSd);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(await screen.findByLabelText(/base url/i), { target: { value: baseUrl } });
  }

  it('asks for the credentials when the base URL moves to another host, and says why', async () => {
    await editBaseUrl(TARGET, 'https://other-b.example.com');

    expect(screen.getByTestId('stc-credentials-required-hint')).toHaveTextContent(
      /base URL changed.*username and password again/i,
    );
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(notify.error).toHaveBeenCalledTimes(1));
    expect(notify.error.mock.calls[0][0]).toMatch(/username and password/i);
    expect(api.updateSyncTarget).not.toHaveBeenCalled();
  });

  it('names the API key for an API key target', async () => {
    await editBaseUrl({ ...TARGET, credentials: { api_key: '***key1' } }, 'https://other-b.example.com');

    expect(screen.getByTestId('stc-credentials-required-hint')).toHaveTextContent(/API key again/i);
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(notify.error).toHaveBeenCalledTimes(1));
    expect(notify.error.mock.calls[0][0]).toMatch(/API key/);
    expect(api.updateSyncTarget).not.toHaveBeenCalled();
  });

  it('saves the move with the credentials entered', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET });
    await editBaseUrl(TARGET, 'https://other-b.example.com');
    fireEvent.change(screen.getByLabelText(/username/i), { target: { value: 'admin' } });
    fireEvent.change(screen.getByLabelText(/^password/i), { target: { value: 'secret-2' } });

    expect(screen.queryByTestId('stc-credentials-required-hint')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
    expect(api.updateSyncTarget).toHaveBeenCalledWith(7, {
      name: 'Living Room B',
      base_url: 'https://other-b.example.com',
      insecure: false,
      credentials: { username: 'admin', password: 'secret-2' },
    });
  });

  it('asks for the credentials when only the path changes', async () => {
    // A sync target sends every request to base URL + path, so behind a
    // path-routed proxy the path picks the instance.
    await editBaseUrl(TARGET, 'https://b.example.com/dispatcharr-c');

    expect(screen.getByTestId('stc-credentials-required-hint')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(notify.error).toHaveBeenCalledTimes(1));
    expect(api.updateSyncTarget).not.toHaveBeenCalled();
  });

  it('does not ask for a trailing slash or a scheme or host case change', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET });
    await editBaseUrl(TARGET, 'HTTPS://B.Example.com/');

    expect(screen.queryByTestId('stc-credentials-required-hint')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
    expect(notify.error).not.toHaveBeenCalled();
  });

  it('asks for a stored Schedules Direct password even with no Schedules Direct source here', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET });
    await editBaseUrl({ ...TARGET, has_schedules_direct_password: true }, 'https://other-b.example.com');
    fireEvent.change(screen.getByLabelText(/username/i), { target: { value: 'admin' } });
    fireEvent.change(screen.getByLabelText(/^password/i), { target: { value: 'secret-2' } });

    // The field is shown because a password is stored, though no source needs it on create.
    expect(screen.getByTestId('stc-sd-password-required-hint')).toHaveTextContent(
      /base URL changed.*Schedules Direct password again/i,
    );
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));
    await waitFor(() => expect(notify.error).toHaveBeenCalledTimes(1));
    expect(notify.error.mock.calls[0][0]).toMatch(/Schedules Direct password/);
    expect(notify.error.mock.calls[0][0]).not.toMatch(/username and password/i);
    expect(api.updateSyncTarget).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText(/^schedules direct password$/i), {
      target: { value: 'sd-2' },
    });
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));
    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
    expect(api.updateSyncTarget).toHaveBeenCalledWith(
      7,
      expect.objectContaining({ schedules_direct_password: 'sd-2' }),
    );
  });

  // Bead ojpre: an explicit control removes a stored Schedules Direct password.
  it('removing the stored Schedules Direct password satisfies a move and sends ""', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET });
    await editBaseUrl({ ...TARGET, has_schedules_direct_password: true }, 'https://other-b.example.com');
    fireEvent.change(screen.getByLabelText(/username/i), { target: { value: 'admin' } });
    fireEvent.change(screen.getByLabelText(/^password/i), { target: { value: 'secret-2' } });
    expect(screen.getByTestId('stc-sd-password-hint')).not.toHaveTextContent(/leave blank/i);

    fireEvent.click(screen.getByTestId('stc-sd-password-remove'));

    expect(screen.queryByTestId('stc-sd-password-required-hint')).not.toBeInTheDocument();
    expect(screen.getByLabelText(/^schedules direct password$/i)).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));
    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
    expect(api.updateSyncTarget).toHaveBeenCalledWith(
      7,
      expect.objectContaining({ schedules_direct_password: '' }),
    );
    expect(notify.error).not.toHaveBeenCalled();
  });

  it('offers removal without a move, and keeps the blank-box help then', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET });
    await renderCard([{ ...TARGET, has_schedules_direct_password: true }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sync-target-edit-7'));

    expect(await screen.findByTestId('stc-sd-password-hint')).toHaveTextContent(
      /leave blank to keep the stored one/i,
    );
    fireEvent.click(screen.getByTestId('stc-sd-password-remove'));
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
    expect((api.updateSyncTarget as Mock).mock.calls[0][1]).toEqual({
      name: 'Living Room B',
      base_url: 'https://b.example.com',
      insecure: false,
      schedules_direct_password: '',
    });
  });

  it('offers no removal control when no Schedules Direct password is stored', async () => {
    await renderCard([TARGET], true);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sync-target-edit-7'));

    expect(await screen.findByTestId('stc-sd-password-field')).toBeInTheDocument();
    expect(screen.queryByTestId('stc-sd-password-remove')).not.toBeInTheDocument();
  });

  // Bead ev1y8 (N4): the backend refuses a query or fragment in a new base URL.
  it.each(['https://b.example.com/?x=1', 'https://b.example.com#top', 'https://b.example.com?'])(
    'refuses a new base URL with a query or fragment (%s) before saving',
    async (baseUrl) => {
      await editBaseUrl({ ...TARGET, credentials: {} }, baseUrl);

      expect(screen.getByTestId('stc-base-url-query-hint')).toHaveTextContent(
        /cannot contain a query \(\?\) or fragment \(#\)/,
      );
      fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

      await waitFor(() => expect(notify.error).toHaveBeenCalledTimes(1));
      expect(notify.error.mock.calls[0][0]).toMatch(/query \(\?\) or fragment/);
      expect(api.updateSyncTarget).not.toHaveBeenCalled();
    },
  );

  it('refuses a query on create too', async () => {
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /add sync target/i }));
    fireEvent.change(await screen.findByLabelText(/^name/i), { target: { value: 'New B' } });
    fireEvent.change(screen.getByLabelText(/base url/i), {
      target: { value: 'https://new-b.example.com/?a=1' },
    });
    fireEvent.click(screen.getByRole('button', { name: /create target/i }));

    await waitFor(() => expect(notify.error).toHaveBeenCalledTimes(1));
    expect(api.createSyncTarget).not.toHaveBeenCalled();
  });

  // Bead er5p5: the backend refuses a backslash anywhere in a new base URL.
  it.each(['https://evil.example\\@b.example.com', 'https://b.example.com/a\\b'])(
    'refuses a new base URL with a backslash (%s) before saving',
    async (baseUrl) => {
      await editBaseUrl({ ...TARGET, credentials: {} }, baseUrl);

      expect(screen.getByTestId('stc-base-url-query-hint')).toHaveTextContent(
        /cannot contain a backslash/,
      );
      fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

      await waitFor(() => expect(notify.error).toHaveBeenCalledTimes(1));
      expect(notify.error.mock.calls[0][0]).toMatch(/backslash/);
      expect(api.updateSyncTarget).not.toHaveBeenCalled();
    },
  );

  // Bead zq888: the backend refuses a user name or password in a new base URL
  // (bead g1aw4); the form says so as the admin types.
  it.each(['https://user:pass@b.example.com', 'https://admin@b.example.com:8443/dispatcharr'])(
    'flags a new base URL with a user name or password (%s) before saving',
    async (baseUrl) => {
      await editBaseUrl({ ...TARGET, credentials: {} }, baseUrl);

      expect(screen.getByTestId('stc-base-url-query-hint')).toHaveTextContent(
        /cannot contain a user name or password \(user:pass@ before the host\)/,
      );
      fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

      await waitFor(() => expect(notify.error).toHaveBeenCalledTimes(1));
      expect(notify.error.mock.calls[0][0]).toMatch(/user name or password/);
      expect(api.updateSyncTarget).not.toHaveBeenCalled();
    },
  );

  it('flags a user name or password on create too, as soon as it is typed', async () => {
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /add sync target/i }));
    fireEvent.change(await screen.findByLabelText(/^name/i), { target: { value: 'New B' } });
    fireEvent.change(screen.getByLabelText(/base url/i), {
      target: { value: 'https://u:p@new-b.example.com' },
    });

    expect(screen.getByTestId('stc-base-url-query-hint')).toHaveTextContent(/user name or password/);
    fireEvent.click(screen.getByRole('button', { name: /create target/i }));
    await waitFor(() => expect(notify.error).toHaveBeenCalledTimes(1));
    expect(api.createSyncTarget).not.toHaveBeenCalled();
  });

  it.each([
    'https://b.example.com/path@segment',
    'https://b.example.com/api/user@example.com',
  ])('does not flag an @ after the host (%s)', async (baseUrl) => {
    await editBaseUrl({ ...TARGET, credentials: {} }, baseUrl);

    expect(screen.queryByTestId('stc-base-url-query-hint')).not.toBeInTheDocument();
  });

  it('leaves the redacted base URL of a stored userinfo target alone', async () => {
    const stored = { ...TARGET, base_url: 'https://***REDACTED***@b.example.com' };
    (api.updateSyncTarget as Mock).mockResolvedValue(stored);
    await renderCard([stored]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(await screen.findByLabelText(/^name/i), { target: { value: 'Renamed' } });

    expect(screen.queryByTestId('stc-base-url-query-hint')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));
    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
  });

  it('leaves a stored base URL that already has a backslash alone', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET });
    await renderCard([{ ...TARGET, base_url: 'https://b.example.com/a\\b' }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(await screen.findByLabelText(/^name/i), { target: { value: 'Renamed' } });

    expect(screen.queryByTestId('stc-base-url-query-hint')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));
    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
  });

  it('leaves a stored base URL that already has a query alone', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET });
    await renderCard([{ ...TARGET, base_url: 'https://b.example.com/?legacy=1' }]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(await screen.findByLabelText(/^name/i), { target: { value: 'Renamed' } });

    expect(screen.queryByTestId('stc-base-url-query-hint')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));
    await waitFor(() => expect(api.updateSyncTarget).toHaveBeenCalledTimes(1));
  });

  it("shows the backend's refusal and keeps the form open", async () => {
    // The form's check is advisory; the backend decides. Its 400 names each
    // missing secret, and that message is what the operator sees.
    const refusal =
      "The sync target's username and password are required when changing its base URL: " +
      'send credentials with the new base_url';
    (api.updateSyncTarget as Mock).mockRejectedValue(new Error(refusal));
    await editBaseUrl(TARGET, 'HTTPS://B.example.com/');
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(notify.error).toHaveBeenCalledWith(refusal, 'Cross-Instance Sync'));
    expect(screen.getByLabelText(/base url/i)).toHaveValue('HTTPS://B.example.com/');
  });

  it('keeps icon names out of the target action buttons', async () => {
    (api.runTask as Mock).mockResolvedValue({ success: true, message: 'preview ok' });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());

    expect(screen.getByRole('button', { name: 'Enabled' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Add sync target' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Sync now (preview)' }));
    await waitFor(() => expect(api.runTask).toHaveBeenCalledTimes(1));

    expect(await screen.findByRole('button', { name: 'Apply' })).toBe(
      screen.getByTestId('sync-target-apply-7'),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Add sync target' }));
    expect(screen.getByRole('button', { name: 'Create target' })).toBeInTheDocument();
  });
});

/**
 * Bead lpx5d: a target moved to another base URL pushes nothing until an
 * Apply is confirmed for the new destination. The card says so on the row,
 * the Apply confirmation names the host and the providers whose credentials
 * go there (from the preview, names only), and the confirmed Apply carries
 * the credential version the preview described.
 */
describe('SyncTargetsCard moved destination (lpx5d)', () => {
  const MOVED: api.SyncTarget = {
    ...TARGET,
    base_url: 'https://***REDACTED***@c.example.net:8443/dispatcharr',
    credential_version: 4,
    destination_unconfirmed: true,
  };
  const PREVIEW = {
    success: true,
    message: 'Sync dry-run complete',
    details: {
      pending_destination: {
        host: 'c.example.net:8443',
        providers: ['Provider One', 'Guide (Sports)'],
        credential_version: 4,
      },
    },
  };

  beforeEach(() => {
    vi.clearAllMocks();
  });

  async function previewAndOpenApply(target: api.SyncTarget) {
    (api.runTask as Mock).mockResolvedValue(PREVIEW);
    await renderCard([target]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sync-target-preview-7'));
    fireEvent.click(await screen.findByTestId('sync-target-apply-7'));
    return screen.getByRole('dialog', { name: 'Apply Sync' });
  }

  it('says on the row that nothing is sent to the new host until Apply is confirmed', async () => {
    await renderCard([MOVED]);
    const note = await screen.findByTestId('sync-target-move-pending-7');
    expect(note).toHaveTextContent('c.example.net:8443');
    expect(note).toHaveTextContent(/nothing is sent/i);
    expect(note).not.toHaveTextContent('REDACTED');
  });

  it('shows no move note for a target that did not move', async () => {
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    expect(screen.queryByTestId('sync-target-move-pending-7')).not.toBeInTheDocument();
  });

  it('names the host and the providers in the Apply confirmation, then confirms that version', async () => {
    const dialog = await previewAndOpenApply(MOVED);

    // The host is matched exactly, as its own element in the description.
    const description = document.getElementById(dialog.getAttribute('aria-describedby') ?? '');
    expect(description).not.toBeNull();
    expect(
      within(description as HTMLElement).getAllByText('c.example.net:8443', { selector: 'strong' }),
    ).toHaveLength(1);
    expect(dialog).toHaveAccessibleDescription(/Provider One, Guide \(Sports\)/);
    fireEvent.change(within(dialog).getByLabelText(/Type .* to confirm/), {
      target: { value: 'Living Room B' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Apply sync' }));

    await waitFor(() => expect(api.runTask).toHaveBeenCalledTimes(2));
    expect(api.runTask).toHaveBeenLastCalledWith('dbas_sync_7', undefined, {
      sync_target_id: 7,
      confirm_apply: true,
      confirm_destination_version: 4,
    });
  });

  it('says when the preview found no provider credentials to send', async () => {
    (api.runTask as Mock).mockResolvedValue({
      ...PREVIEW,
      details: { pending_destination: { ...PREVIEW.details.pending_destination, providers: [] } },
    });
    await renderCard([MOVED]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sync-target-preview-7'));
    fireEvent.click(await screen.findByTestId('sync-target-apply-7'));

    expect(screen.getByRole('dialog', { name: 'Apply Sync' })).toHaveAccessibleDescription(
      /no provider credentials/i,
    );
  });

  // Bead uue87: the preview names the schedules a confirmed Apply re-enables,
  // and the confirmation lists them before the admin confirms.
  async function openApplyWithSchedules(schedules: unknown) {
    (api.runTask as Mock).mockResolvedValue({
      ...PREVIEW,
      details: { pending_destination: { ...PREVIEW.details.pending_destination, schedules } },
    });
    await renderCard([MOVED]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sync-target-preview-7'));
    fireEvent.click(await screen.findByTestId('sync-target-apply-7'));
    return screen.getByRole('dialog', { name: 'Apply Sync' });
  }

  it('names the schedules confirming re-enables in the Apply confirmation', async () => {
    const dialog = await openApplyWithSchedules(['Nightly', 'Every 6 hours']);

    expect(dialog).toHaveAccessibleDescription(
      /scheduled syncs 'Nightly', 'Every 6 hours' apply to c\.example\.net:8443 again/,
    );
  });

  it('names a single schedule in the singular', async () => {
    const dialog = await openApplyWithSchedules(['Nightly']);

    expect(dialog).toHaveAccessibleDescription(
      /scheduled sync 'Nightly' applies to c\.example\.net:8443 again/,
    );
  });

  it('says nothing about schedules when the preview names none', async () => {
    const dialog = await openApplyWithSchedules([]);

    expect(dialog).not.toHaveAccessibleDescription(/scheduled sync/i);
  });

  it('says nothing about schedules for a preview from before the field existed', async () => {
    const dialog = await previewAndOpenApply(MOVED);

    expect(dialog).not.toHaveAccessibleDescription(/scheduled sync/i);
  });

  it('tells the operator after a saved move that nothing is sent until Apply', async () => {
    (api.updateSyncTarget as Mock).mockResolvedValue({ ...TARGET, destination_unconfirmed: true });
    await renderCard([TARGET]);
    await waitFor(() => expect(screen.getByText('Living Room B')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sync-target-edit-7'));
    fireEvent.change(await screen.findByLabelText(/base url/i), {
      target: { value: 'https://other-b.example.com' },
    });
    fireEvent.change(screen.getByLabelText(/username/i), { target: { value: 'admin' } });
    fireEvent.change(screen.getByLabelText(/^password/i), { target: { value: 'secret-2' } });
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(notify.success).toHaveBeenCalledTimes(1));
    expect(notify.success.mock.calls[0][0]).toMatch(/nothing is sent .* until you run a preview and confirm Apply/i);
  });
});

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { EPGSource } from '../types';
import * as api from '../services/api';
import { GuideMigrationModal } from './GuideMigrationModal';

vi.mock('../services/api', () => ({
  previewGuideMigration: vi.fn(),
  applyGuideMigration: vi.fn(),
}));

const sources = [
  { id: 1, name: 'IPTV', source_type: 'xmltv' },
  { id: 2, name: 'Gracenote', source_type: 'schedules_direct' },
] as EPGSource[];

const preview: api.GuideMigrationPreview = {
  target_source_id: 2,
  target_source_name: 'Gracenote',
  preview_token: 'signed',
  counts: {
    ready: 1,
    already_target: 0,
    unassigned: 0,
    missing_lcn: 0,
    missing_target: 1,
    ambiguous_target: 0,
    unsupported_origin: 0,
  },
  rows: [
    {
      channel_id: 7,
      channel_name: 'News',
      current_epg_data_id: 11,
      current_source_id: 1,
      current_source_name: 'IPTV',
      lcn: '10101',
      target_epg_data_id: 22,
      target_name: 'News SD',
      current_tvg_id: 'iptv.news',
      target_tvg_id: '10101',
      status: 'ready',
    },
    {
      channel_id: 8,
      channel_name: 'Local',
      current_epg_data_id: 12,
      current_source_id: 1,
      current_source_name: 'IPTV',
      lcn: '20202',
      target_epg_data_id: null,
      target_name: null,
      current_tvg_id: 'iptv.local',
      target_tvg_id: null,
      status: 'missing_target',
    },
  ],
};

// The preview is a mock that resolves immediately, so rendering it takes
// milliseconds; the only way `findByText('News SD')` can fail is the library's
// 1000 ms default expiring on a starved runner (bead
// enhancedchannelmanager-wf6dq.8: seen once in 4194, DEFAULTED PO to review).
// The wait is still on the rendered row, never on a fixed delay, so a real
// failure to render still fails; this only moves the starvation threshold.
//
// The wait must stay UNDER vitest's own 5000 ms `testTimeout`: a wait equal to
// it cannot report what it was waiting for, because the test dies first with a
// bare "Test timed out" (bead enhancedchannelmanager-5dckk, see the note in
// tabs/PendingMergesPage.test.tsx). So the waits are 3000 ms, and this file's
// per-test budget is raised above the several sequential waits a test makes.
const ASYNC_FIND_TIMEOUT_MS = 3000;
const PREVIEW_RENDER_TIMEOUT_MS = ASYNC_FIND_TIMEOUT_MS;
const FIND_OPTIONS = { timeout: ASYNC_FIND_TIMEOUT_MS };

describe('GuideMigrationModal', { timeout: 20_000 }, () => {
  beforeEach(() => vi.clearAllMocks());

  it('requires a target, preview, and explicit confirmation before apply', async () => {
    vi.mocked(api.previewGuideMigration).mockResolvedValue(preview);
    vi.mocked(api.applyGuideMigration).mockImplementation(async (_preview, progress) => {
      progress?.({
        batch_id: '0123456789abcdef0123456789abcdef',
        status: 'running',
        processed: 0,
        total: 1,
        result: {
          mutated: 0,
          updated: 0,
          audit_failed: 0,
          skipped: 0,
          failed: 0,
          results: [],
          batch_id: '0123456789abcdef0123456789abcdef',
        },
      });
      return {
        mutated: 1,
        updated: 1,
        audit_failed: 0,
        skipped: 0,
        failed: 0,
        results: [{ channel_id: 7, status: 'updated' }],
        batch_id: '0123456789abcdef0123456789abcdef',
      };
    });
    const onApplied = vi.fn();
    const onClose = vi.fn();
    render(
      <GuideMigrationModal
        isOpen
        sources={sources}
        onClose={onClose}
        onApplied={onApplied}
      />
    );

    const dialog = screen.getByRole('dialog', { name: 'Migrate channel guides' });
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    await waitFor(() =>
      expect(screen.getByLabelText('Target EPG source')).toHaveFocus()
    );
    const previewButton = screen.getByRole('button', { name: 'Preview migration' });
    expect(previewButton).toBeDisabled();
    fireEvent.change(screen.getByLabelText('Target EPG source'), {
      target: { value: '2' },
    });
    fireEvent.click(previewButton);
    expect(
      await screen.findByText('News SD', undefined, { timeout: PREVIEW_RENDER_TIMEOUT_MS })
    ).toBeInTheDocument();
    expect(screen.getByText('No target match: 1')).toBeInTheDocument();

    const applyButton = screen.getByRole('button', { name: 'Apply 1 migration' });
    expect(applyButton).toBeDisabled();
    fireEvent.click(
      screen.getByLabelText('Change guide assignments for exactly 1 ready channel.')
    );
    fireEvent.click(applyButton);

    await waitFor(() =>
      expect(api.applyGuideMigration).toHaveBeenCalledWith(
        preview,
        expect.any(Function),
        expect.any(AbortSignal)
      )
    );
    expect(onApplied).toHaveBeenCalledWith(
      expect.objectContaining({ mutated: 1, updated: 1 })
    );
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByText('News: Updated and audited')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    expect(onClose).toHaveBeenCalled();
  });

  it('never offers apply when every row is unresolved', async () => {
    vi.mocked(api.previewGuideMigration).mockResolvedValue({
      ...preview,
      counts: { ...preview.counts, ready: 0, missing_target: 2 },
      rows: preview.rows.map((row) => ({
        ...row,
        status: 'missing_target' as const,
        target_epg_data_id: null,
        target_name: null,
      })),
    });
    render(
      <GuideMigrationModal
        isOpen
        sources={sources}
        onClose={vi.fn()}
        onApplied={vi.fn()}
      />
    );
    fireEvent.change(screen.getByLabelText('Target EPG source'), {
      target: { value: '2' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Preview migration' }));
    expect(await screen.findByText('Ready: 0', undefined, FIND_OPTIONS)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Apply 0 migrations' })).toBeDisabled();
  });

  it('renders a human label for every apply outcome', async () => {
    const statuses: api.GuideMigrationApplyStatus[] = [
      'updated',
      'updated_audit_failed',
      'ambiguous_target',
      'unsupported_origin',
      'semantic_drift',
      'changed_since_preview',
      'failed',
    ];
    vi.mocked(api.previewGuideMigration).mockResolvedValue(preview);
    vi.mocked(api.applyGuideMigration).mockResolvedValue({
      mutated: 1,
      updated: 1,
      audit_failed: 0,
      skipped: 5,
      failed: 1,
      results: statuses.map((status, index) => ({
        channel_id: 100 + index,
        status,
      })),
      batch_id: '0123456789abcdef0123456789abcdef',
    });
    render(
      <GuideMigrationModal
        isOpen
        sources={sources}
        onClose={vi.fn()}
        onApplied={vi.fn()}
      />
    );
    fireEvent.change(screen.getByLabelText('Target EPG source'), {
      target: { value: '2' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Preview migration' }));
    await screen.findByText('News SD', undefined, { timeout: PREVIEW_RENDER_TIMEOUT_MS });
    fireEvent.click(
      screen.getByLabelText('Change guide assignments for exactly 1 ready channel.')
    );
    fireEvent.click(screen.getByRole('button', { name: 'Apply 1 migration' }));
    for (const label of [
      'Updated and audited',
      'Updated; audit record failed',
      'Skipped: target is no longer unique',
      'Skipped: source type is unsupported',
      'Skipped: guide mapping changed',
      'Skipped: channel changed since preview',
      'Update failed',
    ]) {
      expect(
        await screen.findByText(new RegExp(label), undefined, FIND_OPTIONS)
      ).toBeInTheDocument();
    }
  });

  it('shows polling progress and requires a fresh preview after expiry', async () => {
    vi.mocked(api.previewGuideMigration).mockResolvedValue(preview);
    let rejectApply!: (error: Error) => void;
    vi.mocked(api.applyGuideMigration).mockImplementation(async (_preview, progress) => {
      progress?.({
        batch_id: '0123456789abcdef0123456789abcdef',
        status: 'running',
        processed: 1,
        total: 2,
        result: {
          mutated: 1,
          updated: 1,
          audit_failed: 0,
          skipped: 0,
          failed: 0,
          results: [{ channel_id: 7, status: 'updated' }],
          batch_id: '0123456789abcdef0123456789abcdef',
        },
      });
      return await new Promise((_, reject) => {
        rejectApply = reject;
      });
    });
    render(
      <GuideMigrationModal
        isOpen
        sources={sources}
        onClose={vi.fn()}
        onApplied={vi.fn()}
      />
    );
    fireEvent.change(screen.getByLabelText('Target EPG source'), {
      target: { value: '2' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Preview migration' }));
    await screen.findByText('News SD', undefined, { timeout: PREVIEW_RENDER_TIMEOUT_MS });
    fireEvent.click(
      screen.getByLabelText('Change guide assignments for exactly 1 ready channel.')
    );
    fireEvent.click(screen.getByRole('button', { name: 'Apply 1 migration' }));
    expect(
      await screen.findByText(
        /Processed 1 of 2; mutated 1, audited 1, audit failures 0, skipped 0, failed 0/,
        undefined,
        FIND_OPTIONS
      )
    ).toBeInTheDocument();
    rejectApply(new Error('Preview token expired. Preview again.'));
    expect(await screen.findByRole('alert', undefined, FIND_OPTIONS)).toHaveClass('error-banner');
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Preview migration' })).toHaveFocus()
    );
    expect(screen.queryByText('News SD')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Apply 0 migrations' })).toBeDisabled();
  });

  it('refocuses Preview migration after expiry even if animation frames fire immediately', async () => {
    // Deterministic stand-in for a loaded runner: a frame that runs before React
    // commits would focus the still-disabled button and lose focus to <body>.
    const rafSpy = vi
      .spyOn(window, 'requestAnimationFrame')
      .mockImplementation((callback) => {
        callback(0);
        return 0;
      });
    try {
      vi.mocked(api.previewGuideMigration).mockResolvedValue(preview);
      let rejectApply!: (error: Error) => void;
      vi.mocked(api.applyGuideMigration).mockImplementation(
        async () =>
          await new Promise((_, reject) => {
            rejectApply = reject;
          })
      );
      render(
        <GuideMigrationModal
          isOpen
          sources={sources}
          onClose={vi.fn()}
          onApplied={vi.fn()}
        />
      );
      fireEvent.change(screen.getByLabelText('Target EPG source'), {
        target: { value: '2' },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Preview migration' }));
      await screen.findByText('News SD', undefined, { timeout: PREVIEW_RENDER_TIMEOUT_MS });
      fireEvent.click(
        screen.getByLabelText('Change guide assignments for exactly 1 ready channel.')
      );
      fireEvent.click(screen.getByRole('button', { name: 'Apply 1 migration' }));
      await waitFor(() => expect(api.applyGuideMigration).toHaveBeenCalled());
      rejectApply(new Error('Preview token expired. Preview again.'));
      expect(await screen.findByRole('alert', undefined, FIND_OPTIONS)).toHaveClass('error-banner');
      await waitFor(() =>
        expect(screen.getByRole('button', { name: 'Preview migration' })).toHaveFocus()
      );
    } finally {
      rafSpy.mockRestore();
    }
  });

  it('focuses a generic polling error and preserves batch progress', async () => {
    vi.mocked(api.previewGuideMigration).mockResolvedValue(preview);
    vi.mocked(api.applyGuideMigration).mockImplementation(async (_preview, progress) => {
      progress?.({
        batch_id: '0123456789abcdef0123456789abcdef',
        status: 'running',
        processed: 1,
        total: 2,
        result: {
          mutated: 1,
          updated: 1,
          audit_failed: 0,
          skipped: 0,
          failed: 0,
          results: [{ channel_id: 7, status: 'updated' }],
          batch_id: '0123456789abcdef0123456789abcdef',
        },
      });
      throw new Error(
        'Guide migration 0123456789abcdef0123456789abcdef is no longer available. Verify Dispatcharr.'
      );
    });
    render(
      <GuideMigrationModal
        isOpen
        sources={sources}
        onClose={vi.fn()}
        onApplied={vi.fn()}
      />
    );
    fireEvent.change(screen.getByLabelText('Target EPG source'), {
      target: { value: '2' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Preview migration' }));
    await screen.findByText('News SD', undefined, { timeout: PREVIEW_RENDER_TIMEOUT_MS });
    fireEvent.click(
      screen.getByLabelText('Change guide assignments for exactly 1 ready channel.')
    );
    fireEvent.click(screen.getByRole('button', { name: 'Apply 1 migration' }));
    const alert = await screen.findByRole('alert', undefined, FIND_OPTIONS);
    expect(alert).toHaveTextContent('0123456789abcdef0123456789abcdef');
    await waitFor(() => expect(alert).toHaveFocus());
    expect(
      screen.getByRole('heading', { name: 'Last known migration progress' })
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        'Processed 1 of 2; mutated 1, audited 1, audit failures 0, skipped 0, failed 0.'
      )
    ).toBeInTheDocument();
    expect(
      screen.getByText('Batch 0123456789abcdef0123456789abcdef.')
    ).toBeInTheDocument();
    expect(screen.getByText('News: Updated and audited')).toBeInTheDocument();
  });

  // Bead enhancedchannelmanager-l3und.2. Focus used to be requested with
  // requestAnimationFrame right after setError, so a frame that fired before
  // React committed the banner found no element and focus was lost for good.
  // Running every frame callback immediately is the worst case of that
  // ordering, made deterministic: focus must still reach the banner once it
  // exists.
  describe('error focus does not depend on frame timing', () => {
    beforeEach(() => {
      vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
        callback(0);
        return 0;
      });
    });
    afterEach(() => vi.restoreAllMocks());

    it('focuses the banner for a preview failure', async () => {
      vi.mocked(api.previewGuideMigration).mockRejectedValue(new Error('Dispatcharr unreachable'));
      render(<GuideMigrationModal isOpen sources={sources} onClose={vi.fn()} onApplied={vi.fn()} />);
      fireEvent.change(screen.getByLabelText('Target EPG source'), { target: { value: '2' } });
      fireEvent.click(screen.getByRole('button', { name: 'Preview migration' }));
      const alert = await screen.findByRole('alert', undefined, FIND_OPTIONS);
      await waitFor(() => expect(alert).toHaveFocus());
    });

    it('focuses the banner for an apply failure', async () => {
      vi.mocked(api.previewGuideMigration).mockResolvedValue(preview);
      vi.mocked(api.applyGuideMigration).mockRejectedValue(new Error('Guide migration failed upstream'));
      render(<GuideMigrationModal isOpen sources={sources} onClose={vi.fn()} onApplied={vi.fn()} />);
      fireEvent.change(screen.getByLabelText('Target EPG source'), { target: { value: '2' } });
      fireEvent.click(screen.getByRole('button', { name: 'Preview migration' }));
      await screen.findByText('News SD', undefined, FIND_OPTIONS);
      fireEvent.click(
        screen.getByLabelText('Change guide assignments for exactly 1 ready channel.')
      );
      fireEvent.click(screen.getByRole('button', { name: 'Apply 1 migration' }));
      const alert = await screen.findByRole('alert', undefined, FIND_OPTIONS);
      await waitFor(() => expect(alert).toHaveFocus());
    });
  });

  it('aborts polling when the modal unmounts', async () => {
    vi.mocked(api.previewGuideMigration).mockResolvedValue(preview);
    let observedSignal: AbortSignal | undefined;
    vi.mocked(api.applyGuideMigration).mockImplementation(
      async (_preview, _progress, signal) => {
        observedSignal = signal;
        return await new Promise((_, reject) => {
          signal?.addEventListener('abort', () =>
            reject(new DOMException('aborted', 'AbortError'))
          );
        });
      }
    );
    const rendered = render(
      <GuideMigrationModal
        isOpen
        sources={sources}
        onClose={vi.fn()}
        onApplied={vi.fn()}
      />
    );
    fireEvent.change(screen.getByLabelText('Target EPG source'), {
      target: { value: '2' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Preview migration' }));
    await screen.findByText('News SD', undefined, { timeout: PREVIEW_RENDER_TIMEOUT_MS });
    fireEvent.click(
      screen.getByLabelText('Change guide assignments for exactly 1 ready channel.')
    );
    fireEvent.click(screen.getByRole('button', { name: 'Apply 1 migration' }));
    await waitFor(() => expect(observedSignal).toBeDefined());
    rendered.unmount();
    expect(observedSignal?.aborted).toBe(true);
  });
});

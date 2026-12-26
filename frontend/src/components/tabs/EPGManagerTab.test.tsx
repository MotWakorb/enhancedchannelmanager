/**
 * Unit tests for EPGManagerTab — legacy "Dummy EPG Sources" section folding
 * (bead enhancedchannelmanager-09x38.4).
 *
 * PO DECISION #2 (Option B): the ECM "Dummy EPG Profiles" path is the
 * supported one; the legacy Dispatcharr `source_type=dummy` section is
 * deprecated. When an instance has ZERO legacy dummy sources the whole
 * section disappears (no empty state, no "+ Add"). When legacy sources exist
 * (grandfathered on other deployments) they render — visible, editable — with
 * a deprecation notice and NO new-creation affordance.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useServerDataInvalidation } from '../../hooks/useServerDataInvalidation';
import { EPGManagerTab, getTiedPriorities } from './EPGManagerTab';
import type { EPGSource } from '../../types';
import { HttpError } from '../../services/httpClient';
import { actAsItAppears, typeNatively } from '../../test/utils/dialogOpenRace';

vi.mock('../../services/api', () => ({
  getEPGSources: vi.fn(),
  getEPGSource: vi.fn(),
  updateEPGSource: vi.fn(),
  deleteEPGSource: vi.fn(),
  refreshEPGSource: vi.fn(),
  createEPGSource: vi.fn(),
  triggerEPGImport: vi.fn(),
}));

// Isolate the legacy section: stub the ECM profiles section (it fetches on
// mount) and the legacy edit modal.
vi.mock('../DummyEPGManagerSection', () => ({
  DummyEPGManagerSection: () => <div data-testid="ecm-dummy-epg-profiles" />,
}));
vi.mock('../DummyEPGSourceModal', () => ({
  DummyEPGSourceModal: () => null,
}));

const notificationMocks = vi.hoisted(() => ({
  success: vi.fn(),
  warning: vi.fn(),
  error: vi.fn(),
}));

vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => notificationMocks,
}));

import * as api from '../../services/api';

function makeSource(overrides: Partial<EPGSource>): EPGSource {
  return {
    id: 1,
    name: 'Source',
    source_type: 'xmltv',
    url: 'https://example.com/epg.xml',
    api_key: null,
    username: null,
    is_active: true,
    file_path: null,
    refresh_interval: 24,
    priority: 0,
    status: 'success',
    last_message: null,
    created_at: '2026-07-01T00:00:00Z',
    updated_at: '2026-07-01T00:00:00Z',
    custom_properties: null,
    epg_data_count: '0',
    ...overrides,
  };
}

describe('EPGManagerTab — legacy Dummy EPG Sources section', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('names the source editor and blocks Close, Cancel, and Escape while save is pending', async () => {
    vi.mocked(api.getEPGSources).mockResolvedValue([]);
    vi.mocked(api.createEPGSource).mockReturnValue(new Promise(() => {}));
    render(<EPGManagerTab />);
    fireEvent.click((await screen.findAllByRole('button', { name: /Add Standard EPG/ }))[0]);
    const dialog = screen.getByRole('dialog', { name: 'Add Standard EPG' });
    fireEvent.change(within(dialog).getByLabelText(/Name/), { target: { value: 'Synthetic EPG' } });
    fireEvent.change(within(dialog).getByLabelText(/URL/), { target: { value: 'https://example.invalid/guide.xml' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add EPG' }));
    await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeDisabled());
    expect(within(dialog).getByRole('button', { name: 'Close' })).toBeDisabled();
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(dialog).toBeInTheDocument();
  });

  it('hides the legacy section entirely when there are zero legacy dummy sources', async () => {
    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guru XMLTV', source_type: 'xmltv' }),
    ]);

    render(<EPGManagerTab />);

    // Standard list has rendered.
    expect(await screen.findByText('Guru XMLTV')).toBeInTheDocument();

    // No legacy section header, empty-state, deprecation notice, or Add button.
    expect(screen.queryByText(/Dummy EPG Sources/i)).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Add Dummy EPG/i })
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/No dummy EPG sources/i)
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/deprecated/i)
    ).not.toBeInTheDocument();
  });

  it('grandfathers existing legacy dummy sources: visible, manageable, deprecation notice, no Add', async () => {
    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guru XMLTV', source_type: 'xmltv' }),
      makeSource({
        id: 2,
        name: 'Old Dummy Source',
        source_type: 'dummy',
        url: null,
      }),
    ]);

    render(<EPGManagerTab />);

    // Legacy source renders (not stranded).
    expect(await screen.findByText('Old Dummy Source')).toBeInTheDocument();

    // Section header marks it legacy, deprecation notice points to profiles.
    expect(screen.getByText(/Dummy EPG Sources \(Legacy\)/i)).toBeInTheDocument();
    expect(screen.getByText(/deprecated/i)).toBeInTheDocument();
    expect(screen.getByText(/Dummy EPG Profiles/i)).toBeInTheDocument();

    // Manageable: edit/delete/toggle controls still present on the legacy row.
    const legacyRow = screen.getByText('Old Dummy Source').closest('.dummy-source-row') as HTMLElement;
    expect(legacyRow).not.toBeNull();
    const within = (name: RegExp) =>
      Array.from(legacyRow.querySelectorAll('button')).find(
        (b) => name.test(b.getAttribute('aria-label') || '')
      );
    expect(within(/Edit EPG source/i)).toBeTruthy();
    expect(within(/Delete EPG source/i)).toBeTruthy();
    expect(within(/Enable EPG source|Disable EPG source/i)).toBeTruthy();

    // No new-creation affordance.
    expect(
      screen.queryByRole('button', { name: /Add Dummy EPG/i })
    ).not.toBeInTheDocument();
  });
});

describe('EPGManagerTab: editing a source (bead e5inp)', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('keeps a name typed the moment the editor appears after fetching the source', async () => {
    const listed = makeSource({ id: 5, name: 'Guru XMLTV' });
    vi.mocked(api.getEPGSources).mockResolvedValue([listed]);
    vi.mocked(api.getEPGSource).mockResolvedValue({ ...listed });
    render(<EPGManagerTab />);
    const edit = await screen.findByRole('button', { name: 'Edit EPG source' });

    // Edit fetches the full source first, so the editor opens from an async
    // update; type in the gap between its commit and its effects.
    const stop = actAsItAppears('input#name', (input) => typeNatively(input, 'Guru Renamed'));
    try {
      fireEvent.click(edit);
      const dialog = await screen.findByRole('dialog', { name: /Edit/ });
      await waitFor(() => expect(within(dialog).getByLabelText(/Name/)).toHaveValue('Guru Renamed'));
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(within(dialog).getByLabelText(/Name/)).toHaveValue('Guru Renamed');
    } finally {
      stop();
    }
  });
});

describe('EPGManagerTab — source lifecycle', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('recovers from a transient failure through the scoped Retry action', async () => {
    vi.mocked(api.getEPGSources)
      .mockRejectedValueOnce(new Error('Network down'))
      .mockResolvedValueOnce([makeSource({ name: 'Recovered EPG' })]);

    render(<EPGManagerTab />);

    expect(await screen.findByRole('status', { name: 'EPG sources unavailable' })).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'Retry loading EPG sources' }));

    expect(await screen.findByText('Recovered EPG')).toBeVisible();
    // Same removal as M3U Manager (bead enhancedchannelmanager-tygwm): the
    // healthy header no longer restates the source count, so recovery is
    // proven by the failure status and its Retry going away.
    expect(screen.queryByRole('status', { name: 'EPG sources unavailable' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry loading EPG sources' })).not.toBeInTheDocument();
    expect(screen.queryByText(/\d+ EPG sources?/)).not.toBeInTheDocument();
    expect(api.getEPGSources).toHaveBeenCalledTimes(2);
  });

  it('does not offer Retry or protected actions for a permission failure', async () => {
    vi.mocked(api.getEPGSources).mockRejectedValue(new HttpError('Forbidden', 403));

    render(<EPGManagerTab />);

    expect(await screen.findByRole('status', { name: 'EPG sources access denied' })).toBeVisible();
    expect(screen.queryByRole('button', { name: /Retry loading/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Add Standard EPG/i })).not.toBeInTheDocument();
  });
});

describe('EPGManagerTab — standard sources section heading', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  // Bead enhancedchannelmanager-7dxx0. The page opened on an unlabelled
  // table: route title, description, then straight into the sources list —
  // while the section below it was labelled "Dummy EPG Profiles". The
  // heading is rendered by PageHeader, so asserting it sits inside
  // `.header-title` is what pins it to the shared section role
  // (15px/600/1.3, asserted from disk in PageHeader.test.tsx) rather than a
  // hand-rolled h2 with per-page typography.
  it('labels the sources table with a section heading rendered above it', async () => {
    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guru XMLTV', source_type: 'xmltv' }),
    ]);

    render(<EPGManagerTab />);

    const list = (await screen.findByText('Guru XMLTV')).closest('.epg-sources-list');
    expect(list).not.toBeNull();

    const heading = screen.getByRole('heading', { level: 2, name: 'EPG Sources' });
    expect(heading.closest('.header-title')).not.toBeNull();
    expect(
      heading.compareDocumentPosition(list as HTMLElement) & Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();
  });

  // The heading is not conditional on there being rows. Beyond keeping the
  // pane's structure stable between states, it repairs an outline that
  // skipped h1 -> h3: the empty state's "No EPG Sources" is an h3 and the
  // route title is the page's only h1.
  it('keeps the heading over the empty state so the outline never skips a level', async () => {
    vi.mocked(api.getEPGSources).mockResolvedValue([]);

    render(<EPGManagerTab />);

    const heading = await screen.findByRole('heading', { level: 2, name: 'EPG Sources' });
    const emptyState = screen.getByRole('heading', { level: 3, name: 'No EPG Sources' });
    expect(
      heading.compareDocumentPosition(emptyState) & Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();
  });
});

describe('getTiedPriorities', () => {
  it('returns priorities shared by two or more sources', () => {
    const sources = [
      makeSource({ id: 1, priority: 5 }),
      makeSource({ id: 2, priority: 5 }),
      makeSource({ id: 3, priority: 9 }),
    ];

    expect(getTiedPriorities(sources)).toEqual(new Set([5]));
  });

  it('returns an empty set when every priority is unique', () => {
    const sources = [
      makeSource({ id: 1, priority: 1 }),
      makeSource({ id: 2, priority: 2 }),
      makeSource({ id: 3, priority: 3 }),
    ];

    expect(getTiedPriorities(sources)).toEqual(new Set());
  });
});

describe('EPGManagerTab — priority-tie badge (bead 09x38.15 item 1)', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('renders a tie badge only on rows sharing a priority', async () => {
    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Tied A', source_type: 'xmltv', priority: 3 }),
      makeSource({ id: 2, name: 'Tied B', source_type: 'xmltv', priority: 3 }),
      makeSource({ id: 3, name: 'Unique C', source_type: 'xmltv', priority: 7 }),
    ]);

    render(<EPGManagerTab />);

    const tiedARow = (await screen.findByText('Tied A')).closest('.epg-source-row') as HTMLElement;
    const tiedBRow = screen.getByText('Tied B').closest('.epg-source-row') as HTMLElement;
    const uniqueRow = screen.getByText('Unique C').closest('.epg-source-row') as HTMLElement;

    expect(tiedARow.querySelector('.priority-tie-badge')).toBeTruthy();
    expect(tiedBRow.querySelector('.priority-tie-badge')).toBeTruthy();
    expect(uniqueRow.querySelector('.priority-tie-badge')).toBeFalsy();
  });
});

/**
 * A completed EPG-source download has to reach `App.epgData` (bead
 * enhancedchannelmanager-3vtim).
 *
 * Drill run 2026-08-08-run17: an operator added an EPG source, watched it reach
 * `status=success`, opened Edit Channel, typed "KERA" — and got "No EPG data
 * found" for a guide Dispatcharr held 14,663 rows of. ZERO `/api/epg/*` requests
 * left the browser for the whole failing attempt: `App.epgData` was still the
 * empty array loaded at startup, before the source existed. Only a full reload
 * (which also forced a re-login) made the identical search return 6 matches.
 *
 * The publish rides the poll that ALREADY runs while a source is transitional —
 * no new polling and no refetch-on-focus, which is the standing condition on
 * bead enhancedchannelmanager-5z7c9.
 */
describe('EPGManagerTab — guide-data invalidation (bead 3vtim)', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  function harness(reload: () => void) {
    function Harness() {
      useServerDataInvalidation('epg-data', reload);
      return <EPGManagerTab />;
    }
    return <Harness />;
  }

  it('publishes epg-data when a downloading source reaches success', async () => {
    const reload = vi.fn();
    vi.mocked(api.getEPGSources)
      .mockResolvedValueOnce([makeSource({ id: 1, name: 'Guru', status: 'fetching' })])
      .mockResolvedValue([
        makeSource({ id: 1, name: 'Guru', status: 'success', updated_at: 'T2' }),
      ]);

    render(harness(reload));
    await screen.findByText('Guru');
    expect(reload).not.toHaveBeenCalled();

    // The transitional poll fires and observes the completed download.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });

    expect(reload).toHaveBeenCalled();
  });

  it('publishes nothing when every source was already settled', async () => {
    const reload = vi.fn();
    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guru', status: 'success' }),
    ]);

    render(harness(reload));
    await screen.findByText('Guru');

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });

    expect(reload).not.toHaveBeenCalled();
  });

  /**
   * Refreshing an EXISTING, already-`success` source (live re-drive 2026-08-09).
   *
   * Measured on the patched container: `EPG Guru US` sat at `status='success'`,
   * the operator hit "Refresh EPG source", and over 6.5 minutes the poll issued
   * 50x `GET /api/epg/sources` and the guide cache was never refetched —
   * `[EPG-REFRESH] 'EPG Guru US' refresh complete in 65.1s` came and went with
   * 0x `GET /api/epg/data`.
   *
   * Two independent causes, both fixed here:
   *
   *   1. The per-source refresh runs its OWN poller, which never called the
   *      fetch wrapper the detection lived inside. Detection now hangs off the
   *      ROWS, so every poller feeds it.
   *   2. Dispatcharr had not flipped off `success` yet when the first poll
   *      landed, so a status-only test either fired on the stale success or
   *      dropped the source from the watch set before the real completion 65s
   *      later. The watch now remembers `updated_at` from the moment of the
   *      click, so a stale `success` is not mistaken for a fresh one.
   */
  it('publishes when an already-successful source is manually refreshed', async () => {
    const reload = vi.fn();
    const settled = makeSource({ id: 1, name: 'Guru', status: 'success', updated_at: 'T1' });
    vi.mocked(api.getEPGSources).mockResolvedValue([settled]);
    vi.mocked(api.refreshEPGSource).mockResolvedValue(undefined as never);

    render(harness(reload));
    await screen.findByText('Guru');

    // Dispatcharr has NOT flipped off `success` yet when the click lands.
    fireEvent.click(screen.getByLabelText('Refresh EPG source'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(reload).not.toHaveBeenCalled();

    // Dispatcharr picks the job up: fetching, then parsing.
    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guru', status: 'fetching', updated_at: 'T1' }),
    ]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(reload).not.toHaveBeenCalled();

    // 65s later it completes, with a bumped updated_at.
    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guru', status: 'success', updated_at: 'T2' }),
    ]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });

    expect(reload).toHaveBeenCalledTimes(1);
  });

  it('publishes once, not once per poll, after a completed refresh', async () => {
    const reload = vi.fn();
    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guru', status: 'success', updated_at: 'T1' }),
    ]);
    vi.mocked(api.refreshEPGSource).mockResolvedValue(undefined as never);

    render(harness(reload));
    await screen.findByText('Guru');
    fireEvent.click(screen.getByLabelText('Refresh EPG source'));

    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guru', status: 'success', updated_at: 'T2' }),
    ]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000);
    });

    expect(reload).toHaveBeenCalledTimes(1);
  });

  it('does not publish when a refresh ends in error — no new guide rows exist', async () => {
    const reload = vi.fn();
    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guru', status: 'success', updated_at: 'T1' }),
    ]);
    vi.mocked(api.refreshEPGSource).mockResolvedValue(undefined as never);

    render(harness(reload));
    await screen.findByText('Guru');
    fireEvent.click(screen.getByLabelText('Refresh EPG source'));

    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guru', status: 'fetching', updated_at: 'T1' }),
    ]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guru', status: 'error', updated_at: 'T2' }),
    ]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });

    expect(reload).not.toHaveBeenCalled();
  });
});

// bead enhancedchannelmanager-vrjwg: EPG source writes, refreshes and the
// Schedules Direct lineup routes are admin-only, so a non-admin gets the tab
// read-only with a notice instead of a refusal after the click.
describe('EPGManagerTab — read-only for a non-admin (vrjwg)', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(api.getEPGSources).mockResolvedValue([
      makeSource({ id: 1, name: 'Guide A', priority: 2 }),
      makeSource({ id: 2, name: 'Guide B', priority: 1 }),
    ]);
  });

  it('disables every source write and shows the notice', async () => {
    render(<EPGManagerTab readOnly />);
    await screen.findByText('Guide A');

    expect(screen.getByTestId('epg-admin-only-notice')).toHaveTextContent(
      'Only an administrator can change EPG sources.',
    );
    for (const button of screen.getAllByRole('button', { name: /Add Standard EPG/ })) {
      expect(button).toBeDisabled();
    }
    expect(screen.getByRole('button', { name: /Refresh All/ })).toBeDisabled();
    expect(screen.getByRole('button', { name: /Reorder/ })).toBeDisabled();
    for (const label of ['Edit EPG source', 'Refresh EPG source', 'Disable EPG source']) {
      for (const button of screen.getAllByRole('button', { name: label })) {
        expect(button).toBeDisabled();
      }
    }
  });

  // bead 5k016: the notice had borrowed `.settings-load-status`, which lives in
  // the Settings chunk's stylesheet and is sticky; it has a shared class now.
  it('styles the notice with the shared admin-only class, not a Settings one', async () => {
    render(<EPGManagerTab readOnly />);
    await screen.findByText('Guide A');

    const notice = screen.getByTestId('epg-admin-only-notice');
    expect(notice).toHaveClass('admin-only-notice');
    expect(notice).not.toHaveClass('settings-load-status');
  });

  it('keeps the controls enabled for an admin', async () => {
    render(<EPGManagerTab />);
    await screen.findByText('Guide A');

    expect(screen.queryByTestId('epg-admin-only-notice')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Refresh All/ })).not.toBeDisabled();
    expect(screen.getAllByRole('button', { name: 'Edit EPG source' })[0]).not.toBeDisabled();
  });
});

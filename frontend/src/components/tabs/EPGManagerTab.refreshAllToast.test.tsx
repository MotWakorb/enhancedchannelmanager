/**
 * EPG Manager "Refresh All" completion toast (bead enhancedchannelmanager-hmr0e).
 *
 * Policy decision of 2026-08-19: announce refresh-all completion through the
 * EXISTING Toast, with a quantity, once per click. The refresh is async (the
 * click only triggers Dispatcharr's import; the tab polls source status every
 * 2s), so the toast must wait for real completion and must not fire on the
 * previous run's stale `success`.
 *
 * Layer: component wiring. The real tab, its real poll loop and the real
 * guide-download watch run under fake timers; only the API and the
 * notification sink are mocked.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { EPGManagerTab } from './EPGManagerTab';
import type { EPGSource } from '../../types';

vi.mock('../../services/api', () => ({
  getEPGSources: vi.fn(),
  getEPGSource: vi.fn(),
  updateEPGSource: vi.fn(),
  deleteEPGSource: vi.fn(),
  refreshEPGSource: vi.fn(),
  createEPGSource: vi.fn(),
  triggerEPGImport: vi.fn(),
  getEPGData: vi.fn(),
}));

vi.mock('../DummyEPGManagerSection', () => ({
  DummyEPGManagerSection: () => null,
}));
vi.mock('../DummyEPGSourceModal', () => ({
  DummyEPGSourceModal: () => null,
}));

const notificationMocks = vi.hoisted(() => ({
  info: vi.fn(),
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
    updated_at: 'T1',
    custom_properties: null,
    epg_data_count: '0',
    ...overrides,
  };
}

/** What the next GET /epg/sources returns; tests move it between polls. */
let rows: EPGSource[] = [];

async function poll() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2000);
  });
}

function toastCalls() {
  return [
    ...notificationMocks.info.mock.calls.map(c => ['info', ...c]),
    ...notificationMocks.success.mock.calls.map(c => ['success', ...c]),
    ...notificationMocks.warning.mock.calls.map(c => ['warning', ...c]),
  ];
}

async function clickRefreshAll() {
  fireEvent.click(screen.getByRole('button', { name: /Refresh All/ }));
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
}

describe('EPGManagerTab Refresh All completion toast', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(api.getEPGSources).mockImplementation(async () => rows);
    vi.mocked(api.triggerEPGImport).mockResolvedValue(undefined as never);
    vi.mocked(api.getEPGData).mockResolvedValue([] as never);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('waits past the stale success, then reports refreshed and failed counts once', async () => {
    rows = [
      makeSource({ id: 1, name: 'Guru' }),
      makeSource({ id: 2, name: 'Gracenote' }),
    ];
    render(<EPGManagerTab />);
    await screen.findByText('Guru');

    await clickRefreshAll();
    // First poll: Dispatcharr has not picked the job up; still the old success.
    await poll();
    expect(toastCalls()).toEqual([]);

    rows = [
      makeSource({ id: 1, name: 'Guru', status: 'fetching' }),
      makeSource({ id: 2, name: 'Gracenote', status: 'parsing' }),
    ];
    await poll();
    expect(toastCalls()).toEqual([]);

    rows = [
      makeSource({ id: 1, name: 'Guru', status: 'success', updated_at: 'T2' }),
      makeSource({ id: 2, name: 'Gracenote', status: 'error', updated_at: 'T2' }),
    ];
    await poll();
    await poll();
    await poll();

    expect(toastCalls()).toEqual([
      ['warning', 'Refreshed 1 of 2 EPG sources. Failed: Gracenote.', 'EPG Manager'],
    ]);
  });

  it('reports a full success with the number of sources', async () => {
    rows = [
      makeSource({ id: 1, name: 'Guru' }),
      makeSource({ id: 2, name: 'Gracenote' }),
      // Inactive sources are not part of the request.
      makeSource({ id: 3, name: 'Old', is_active: false }),
    ];
    render(<EPGManagerTab />);
    await screen.findByText('Guru');

    await clickRefreshAll();
    rows = [
      makeSource({ id: 1, name: 'Guru', status: 'success', updated_at: 'T2' }),
      makeSource({ id: 2, name: 'Gracenote', status: 'success', updated_at: 'T2' }),
      makeSource({ id: 3, name: 'Old', is_active: false }),
    ];
    await poll();

    expect(toastCalls()).toEqual([
      ['success', 'Refreshed all 2 EPG sources.', 'EPG Manager'],
    ]);
  });

  it('reports what is still running when the 10-minute wait runs out', async () => {
    rows = [makeSource({ id: 1, name: 'Guru' }), makeSource({ id: 2, name: 'Huge Feed' })];
    render(<EPGManagerTab />);
    await screen.findByText('Guru');

    await clickRefreshAll();
    rows = [
      makeSource({ id: 1, name: 'Guru', status: 'success', updated_at: 'T2' }),
      makeSource({ id: 2, name: 'Huge Feed', status: 'parsing' }),
    ];
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600_000);
    });

    expect(toastCalls()).toEqual([
      ['warning', 'Refreshed 1 of 2 EPG sources. Still refreshing after 10 minutes: Huge Feed.', 'EPG Manager'],
    ]);
    // Settle the source so the module-level guide watch stands down.
    rows = [
      makeSource({ id: 1, name: 'Guru', status: 'success', updated_at: 'T2' }),
      makeSource({ id: 2, name: 'Huge Feed', status: 'success', updated_at: 'T3' }),
    ];
    await poll();
  });

  it('keeps waiting past the guide watch giving up, and times out with the real wording', async () => {
    // Review of hmr0e: epgGuideWatch drops its watches after 5 minutes. A
    // source that never moves off the stale reading used to end the poll
    // there with "Still refreshing: Guru." and no timeout wording.
    rows = [makeSource({ id: 1, name: 'Guru' })];
    render(<EPGManagerTab />);
    await screen.findByText('Guru');

    await clickRefreshAll();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(330_000);
    });
    expect(toastCalls()).toEqual([]);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(280_000);
    });
    expect(toastCalls()).toEqual([
      ['warning', 'Refreshed 0 of 1 EPG source. Still refreshing after 10 minutes: Guru.', 'EPG Manager'],
    ]);
  });

  it('announces nothing when the import could not be triggered, beyond the error', async () => {
    rows = [makeSource({ id: 1, name: 'Guru' })];
    vi.mocked(api.triggerEPGImport).mockRejectedValue(new Error('down'));
    render(<EPGManagerTab />);
    await screen.findByText('Guru');

    await clickRefreshAll();
    await poll();

    expect(toastCalls()).toEqual([]);
    expect(notificationMocks.error).toHaveBeenCalledWith('Failed to trigger EPG import', 'EPG Manager');
  });
});

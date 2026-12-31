/**
 * Bead enhancedchannelmanager-g5leo: the Guide's date picker asks Dispatcharr
 * for the chosen day.
 *
 * Before this, every date but today showed nothing: the date never reached
 * Dispatcharr. These tests pin that each offered date requests its own window
 * (local midnight to 06:00 the next day), that loading, failure and an empty
 * day read differently, that a slow answer for an old selection never
 * overwrites a newer one, and that an older Dispatcharr disables the picker
 * with the reason instead of silently showing today's programmes.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { GuideTab } from './GuideTab';
import { getDayWindow } from '../../utils/guideWindow';
import { NotificationProvider } from '../../contexts/NotificationContext';
import type { Channel, EPGProgram } from '../../types';

vi.mock('../../services/api');
vi.mock('../PrintGuideModal', () => ({ PrintGuideModal: () => null }));

import * as api from '../../services/api';

const SUPPORTED: api.EPGGridWindowSupport = {
  supported: true,
  reason: null,
  dispatcharr_version: '0.35.1',
  min_dispatcharr_version: '0.31.0',
  max_past_hours: 72,
  max_future_hours: 168,
  max_span_hours: 31,
};

const localDate = (offsetDays: number): string => {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
};

const channel = {
  id: 1, name: 'Synth One', channel_number: 1, channel_group_id: null, logo_id: null,
  tvg_id: 'synth.one', epg_data_id: null, uuid: 'uuid-1', streams: [],
} as unknown as Channel;

function program(title: string, dateValue: string, hour: number): EPGProgram {
  const start = new Date(`${dateValue}T${String(hour).padStart(2, '0')}:00:00`);
  const end = new Date(start.getTime() + 60 * 60 * 1000);
  return { id: hour, title, tvg_id: 'synth.one', start_time: start.toISOString(), end_time: end.toISOString() };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const renderGuide = () =>
  render(<NotificationProvider><GuideTab channels={[channel]} logos={[]} /></NotificationProvider>);

async function chooseDate(label: string) {
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: 'Guide date' }));
  await user.click(screen.getByRole('option', { name: label }));
}

beforeEach(() => {
  vi.mocked(api.getEPGGridWindowSupport).mockResolvedValue(SUPPORTED);
  vi.mocked(api.getEPGGrid).mockResolvedValue([]);
  vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
  vi.mocked(api.getChannelGroups).mockResolvedValue([]);
});

describe('getDayWindow', () => {
  it('spans local midnight to 06:00 the next day', () => {
    const { start, end } = getDayWindow('2027-01-02');
    expect(start.getFullYear()).toBe(2027);
    expect([start.getMonth(), start.getDate(), start.getHours(), start.getMinutes()]).toEqual([0, 2, 0, 0]);
    expect([end.getMonth(), end.getDate(), end.getHours()]).toEqual([0, 3, 6]);
  });
});

describe('GuideTab date window (g5leo)', () => {
  it('requests the selected day, for every date the picker offers', async () => {
    renderGuide();
    await waitFor(() => expect(api.getEPGGrid).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.getEPGGrid).mock.calls[0][0]).toEqual(getDayWindow(localDate(0)));

    await chooseDate('Tomorrow');
    await waitFor(() => expect(api.getEPGGrid).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.getEPGGrid).mock.calls[1][0]).toEqual(getDayWindow(localDate(1)));

    await chooseDate('Yesterday');
    await waitFor(() => expect(api.getEPGGrid).toHaveBeenCalledTimes(3));
    expect(vi.mocked(api.getEPGGrid).mock.calls[2][0]).toEqual(getDayWindow(localDate(-1)));
  });

  it('replaces the programmes with the chosen day\'s', async () => {
    vi.mocked(api.getEPGGrid)
      .mockResolvedValueOnce([program('Today Show', localDate(0), 12)])
      .mockResolvedValueOnce([
        program('Tomorrow Show', localDate(1), 12),
        program('Tomorrow Late', localDate(1), 20),
      ]);
    renderGuide();
    await waitFor(() => expect(screen.getByText(/1 programs loaded/)).toBeInTheDocument());
    await chooseDate('Tomorrow');
    await waitFor(() => expect(screen.getByText(/2 programs loaded/)).toBeInTheDocument());
    expect(screen.queryByText(/No programme data/)).not.toBeInTheDocument();
  });

  it('says a day has no data, distinctly from loading and from an error', async () => {
    const pending = deferred<EPGProgram[]>();
    vi.mocked(api.getEPGGrid).mockReturnValueOnce(pending.promise);
    renderGuide();
    expect(await screen.findByText(/Loading programmes for Today/)).toBeInTheDocument();
    expect(screen.queryByText(/No programme data/)).not.toBeInTheDocument();

    pending.resolve([]);
    expect(await screen.findByText(/No programme data for Today/)).toBeInTheDocument();
    expect(screen.queryByText(/Loading programmes/)).not.toBeInTheDocument();

    vi.mocked(api.getEPGGrid).mockRejectedValueOnce(new Error('The guide window may end at most 7 days after now.'));
    await chooseDate('Tomorrow');
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Could not load programmes for Tomorrow');
    expect(alert).toHaveTextContent('7 days after now');
    expect(screen.queryByText(/No programme data/)).not.toBeInTheDocument();
  });

  it('never lets a stale answer overwrite a newer selection', async () => {
    const todayAnswer = deferred<EPGProgram[]>();
    const tomorrowAnswer = deferred<EPGProgram[]>();
    vi.mocked(api.getEPGGrid)
      .mockReturnValueOnce(todayAnswer.promise)
      .mockReturnValueOnce(tomorrowAnswer.promise);
    renderGuide();
    await waitFor(() => expect(api.getEPGGrid).toHaveBeenCalledTimes(1));

    await chooseDate('Tomorrow');
    await waitFor(() => expect(api.getEPGGrid).toHaveBeenCalledTimes(2));
    // The first request was aborted when the selection changed.
    const firstSignal = vi.mocked(api.getEPGGrid).mock.calls[0][1]?.signal;
    expect(firstSignal?.aborted).toBe(true);

    tomorrowAnswer.resolve([program('Tomorrow Show', localDate(1), 12), program('Tomorrow Late', localDate(1), 20)]);
    await waitFor(() => expect(screen.getByText(/2 programs loaded/)).toBeInTheDocument());

    // The old answer arrives late and must be dropped.
    todayAnswer.resolve([program('Today Show', localDate(0), 12)]);
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.getByText(/2 programs loaded/)).toBeInTheDocument();
    expect(screen.queryByText(/1 programs loaded/)).not.toBeInTheDocument();
  });

  it('disables the date picker with the reason on an older Dispatcharr', async () => {
    const reason = 'Dispatcharr 0.28.2 serves only the default guide window, the last hour and the next 24 hours. '
      + 'Choosing another day or a channel profile needs Dispatcharr 0.31.0 or later.';
    vi.mocked(api.getEPGGridWindowSupport).mockResolvedValue({
      ...SUPPORTED, supported: false, reason, dispatcharr_version: '0.28.2',
    });
    renderGuide();
    expect(await screen.findByText(reason)).toBeInTheDocument();
    const picker = screen.getByRole('button', { name: 'Guide date' });
    expect(picker).toHaveAttribute('aria-disabled', 'true');
    expect(picker).toHaveAttribute('aria-describedby', 'guide-date-unavailable');
    await waitFor(() => expect(api.getEPGGrid).toHaveBeenCalledTimes(1));
    // The default request, unchanged: no window at all.
    expect(vi.mocked(api.getEPGGrid).mock.calls[0]).toEqual([]);
  });

  it('treats an unreadable support check as unsupported, not as today-only silence', async () => {
    vi.mocked(api.getEPGGridWindowSupport).mockRejectedValue(new Error('network'));
    renderGuide();
    expect(await screen.findByText(/could not check whether Dispatcharr accepts a guide time window/)).toBeInTheDocument();
    await waitFor(() => expect(api.getEPGGrid).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.getEPGGrid).mock.calls[0]).toEqual([]);
  });
});

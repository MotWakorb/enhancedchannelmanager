/**
 * Real-render tests for every Recharts chart on the Stats tab
 * (bead enhancedchannelmanager-4ba6m, recharts 2 -> 3 upgrade).
 *
 * The per-panel unit tests (StatsTab, EnhancedStatsPanel, UserStatsPanel,
 * ProvidersPanel) `vi.mock('recharts')` wholesale, so they cannot notice a
 * recharts major bump changing what actually reaches the DOM. This file does
 * NOT mock recharts: it renders the four production panels against the real
 * library and asserts on the SVG that recharts emits.
 *
 * jsdom has no layout engine, so ResponsiveContainer would measure 0x0 and
 * render nothing. Per recharts' jsdom guidance we give it a fixed size by
 * stubbing getBoundingClientRect / offsetWidth / offsetHeight and a
 * ResizeObserver that reports that size.
 *
 * Per chart we assert: the `svg.recharts-surface` exists, the expected series
 * element(s) exist (line / bar / area / reference line), and the chart is
 * keyboard-focusable (recharts 3 `accessibilityLayer` defaults to true and
 * puts tabindex="0" on the chart wrapper; 2.x did not).
 */
import { describe, it, expect, vi, beforeAll, afterAll, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { StatsTab } from './StatsTab';
import { EnhancedStatsPanel } from './EnhancedStatsPanel';
import { UserStatsPanel } from './UserStatsPanel';
import { ProvidersPanel } from './ProvidersPanel';
import * as api from '../../services/api';
import type {
  UniqueViewersSummary,
  ChannelBandwidthStats,
  ChannelUniqueViewers,
  WatchTimeTotalsResponse,
  WatchTimeDailyResponse,
  WatchTimeChannelBreakdownResponse,
  ProviderBufferingResponse,
  ProviderWatchTimeResponse,
  ProviderHeatmapResponse,
  ProviderBitrateResponse,
  BandwidthSummary,
  M3UAccount,
} from '../../types';

vi.mock('../../services/api');

// NOTE: recharts is deliberately NOT mocked here.

vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => ({
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
    info: vi.fn(),
  }),
}));

vi.mock('../../hooks/useAuth', () => ({
  useAuth: () => ({
    user: {
      id: 1, username: 'admin', email: null, display_name: null,
      is_admin: true, is_active: true, auth_provider: 'local', external_id: null,
    },
    authStatus: null,
    isLoading: false,
    isAuthenticated: true,
    login: vi.fn(),
    loginWithDispatcharr: vi.fn(),
    logout: vi.fn(),
    refreshUser: vi.fn(),
  }),
}));

// ---------------------------------------------------------------------------
// Fixed-size layout for ResponsiveContainer under jsdom.
// ---------------------------------------------------------------------------
const FIXED_WIDTH = 800;
const FIXED_HEIGHT = 300;

class FixedSizeResizeObserver {
  private callback: ResizeObserverCallback;
  constructor(callback: ResizeObserverCallback) {
    this.callback = callback;
  }
  observe(target: Element) {
    const rect = {
      width: FIXED_WIDTH, height: FIXED_HEIGHT, x: 0, y: 0,
      top: 0, left: 0, right: FIXED_WIDTH, bottom: FIXED_HEIGHT,
      toJSON: () => ({}),
    } as DOMRectReadOnly;
    this.callback(
      [{
        target,
        contentRect: rect,
        borderBoxSize: [{ inlineSize: FIXED_WIDTH, blockSize: FIXED_HEIGHT }],
        contentBoxSize: [{ inlineSize: FIXED_WIDTH, blockSize: FIXED_HEIGHT }],
        devicePixelContentBoxSize: [],
      } as unknown as ResizeObserverEntry],
      this as unknown as ResizeObserver,
    );
  }
  unobserve() {}
  disconnect() {}
}

let originalResizeObserver: typeof ResizeObserver;
let originalGetBoundingClientRect: typeof HTMLElement.prototype.getBoundingClientRect;
// Layout properties jsdom reports as 0. recharts 2 measures via
// getBoundingClientRect/offsetWidth; recharts 3 measures via clientWidth/
// clientHeight and only uses ResizeObserver as a "measure again" trigger.
const STUBBED_LAYOUT_PROPS: Record<string, number> = {
  offsetWidth: FIXED_WIDTH,
  offsetHeight: FIXED_HEIGHT,
  clientWidth: FIXED_WIDTH,
  clientHeight: FIXED_HEIGHT,
};
const originalLayoutProps = new Map<string, PropertyDescriptor | undefined>();

beforeAll(() => {
  originalResizeObserver = window.ResizeObserver;
  window.ResizeObserver = FixedSizeResizeObserver as unknown as typeof ResizeObserver;

  originalGetBoundingClientRect = HTMLElement.prototype.getBoundingClientRect;
  HTMLElement.prototype.getBoundingClientRect = function (this: HTMLElement) {
    if (!this.classList.contains('recharts-responsive-container')) {
      return originalGetBoundingClientRect.call(this);
    }
    return {
      width: FIXED_WIDTH, height: FIXED_HEIGHT, x: 0, y: 0,
      top: 0, left: 0, right: FIXED_WIDTH, bottom: FIXED_HEIGHT,
      toJSON: () => ({}),
    } as DOMRect;
  };
  for (const [prop, value] of Object.entries(STUBBED_LAYOUT_PROPS)) {
    const proto = prop.startsWith('offset') ? HTMLElement.prototype : Element.prototype;
    const original = Object.getOwnPropertyDescriptor(proto, prop);
    originalLayoutProps.set(prop, original);
    // Only the ResponsiveContainer gets the fixed size. Stubbing every
    // element would also inflate <Legend> (recharts measures it the same
    // way) and squeeze the plot area to zero height.
    Object.defineProperty(proto, prop, {
      configurable: true,
      get(this: Element) {
        return this.classList.contains('recharts-responsive-container')
          ? value
          : ((original?.get?.call(this) as number | undefined) ?? 0);
      },
    });
  }
});

afterAll(() => {
  window.ResizeObserver = originalResizeObserver;
  HTMLElement.prototype.getBoundingClientRect = originalGetBoundingClientRect;
  for (const [prop, descriptor] of originalLayoutProps) {
    const proto = prop.startsWith('offset') ? HTMLElement.prototype : Element.prototype;
    if (descriptor) Object.defineProperty(proto, prop, descriptor);
    else delete (proto as unknown as Record<string, unknown>)[prop];
  }
  originalLayoutProps.clear();
});

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
function chartWrappers(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>('.recharts-wrapper'));
}

function seriesCount(wrapper: HTMLElement, selector: string): number {
  return wrapper.querySelectorAll(selector).length;
}

/**
 * Wait until at least `n` recharts wrappers have mounted AND each has drawn
 * at least one series element (a chart can mount with empty data before the
 * panel's fetch resolves, in which case it has a surface but no series).
 */
async function waitForCharts(container: HTMLElement, n: number): Promise<HTMLElement[]> {
  const anySeries = Object.values(SELECTORS).join(', ');
  await waitFor(() => {
    const wrappers = chartWrappers(container);
    expect(wrappers.length).toBeGreaterThanOrEqual(n);
    for (const w of wrappers) expect(w.querySelector(anySeries)).not.toBeNull();
  });
  return chartWrappers(container);
}

// Direct child only: a <Legend> also renders small `svg.recharts-surface`
// icons deeper inside the wrapper, which must not be mistaken for the chart.
const SURFACE = ':scope > svg.recharts-surface';

function expectSurface(wrapper: HTMLElement) {
  expect(wrapper.querySelector(SURFACE)).not.toBeNull();
}

function isFocusable(wrapper: HTMLElement): boolean {
  // recharts 3 puts tabindex on the wrapper and/or the surface.
  return (
    wrapper.getAttribute('tabindex') === '0' ||
    wrapper.querySelector(SURFACE)?.getAttribute('tabindex') === '0'
  );
}

const SELECTORS = {
  line: '.recharts-line-curve',
  bar: '.recharts-bar-rectangle',
  area: '.recharts-area-area',
  refLine: '.recharts-reference-line',
} as const;

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.restoreAllMocks();
});

// ---------------------------------------------------------------------------
// EnhancedStatsPanel: Daily Unique Viewers (LineChart) + Channel Bandwidth (BarChart)
// ---------------------------------------------------------------------------
describe('real recharts: EnhancedStatsPanel', () => {
  const uniqueViewers: UniqueViewersSummary = {
    period_days: 0,
    total_unique_viewers: 150,
    today_unique_viewers: 25,
    total_connections: 500,
    avg_watch_seconds: 3600,
    daily_unique: [
      { date: '2026-02-01', unique_count: 20 },
      { date: '2026-02-02', unique_count: 25 },
      { date: '2026-02-03', unique_count: 30 },
      { date: '2026-02-04', unique_count: 22 },
      { date: '2026-02-05', unique_count: 28 },
    ],
    top_viewers: [
      { ip_address: '192.168.1.100', connection_count: 50, total_watch_seconds: 7200 },
    ],
  };
  const bandwidth: ChannelBandwidthStats[] = [
    { channel_id: 'ch-1', channel_name: 'ESPN', total_bytes: 1073741824, total_connections: 100, total_watch_seconds: 36000, peak_clients: 0 },
    { channel_id: 'ch-2', channel_name: 'CNN', total_bytes: 536870912, total_connections: 80, total_watch_seconds: 28800, peak_clients: 0 },
    { channel_id: 'ch-3', channel_name: 'HBO', total_bytes: 268435456, total_connections: 60, total_watch_seconds: 21600, peak_clients: 0 },
  ];
  const channelViewers: ChannelUniqueViewers[] = [
    { channel_id: 'ch-1', channel_name: 'ESPN', unique_viewers: 45, total_connections: 0, total_watch_seconds: 0 },
  ];

  beforeEach(() => {
    vi.mocked(api.getUniqueViewersSummary).mockResolvedValue(uniqueViewers);
    vi.mocked(api.getChannelBandwidthStats).mockResolvedValue(bandwidth);
    vi.mocked(api.getUniqueViewersByChannel).mockResolvedValue(channelViewers);
  });

  it('renders the daily-viewers line chart as real SVG', async () => {
    const { container } = render(<EnhancedStatsPanel />);
    const wrappers = await waitForCharts(container, 1);
    expect(wrappers).toHaveLength(1);
    expectSurface(wrappers[0]);
    expect(seriesCount(wrappers[0], SELECTORS.line)).toBe(1);
  });

  it('renders the channel-bandwidth bar chart as real SVG (one bar per channel)', async () => {
    const { container } = render(<EnhancedStatsPanel />);
    fireEvent.click(await screen.findByRole('button', { name: 'Channel Bandwidth' }));
    await waitFor(() => {
      expect(container.querySelector('.recharts-bar-rectangle')).not.toBeNull();
    });
    const wrappers = chartWrappers(container);
    expect(wrappers).toHaveLength(1);
    expectSurface(wrappers[0]);
    expect(seriesCount(wrappers[0], SELECTORS.bar)).toBe(3);
  });

  it('makes both charts keyboard-focusable (accessibilityLayer)', async () => {
    const { container } = render(<EnhancedStatsPanel />);
    const line = (await waitForCharts(container, 1))[0];
    expect(isFocusable(line)).toBe(true);
    fireEvent.click(await screen.findByRole('button', { name: 'Channel Bandwidth' }));
    await waitFor(() => {
      expect(container.querySelector('.recharts-bar-rectangle')).not.toBeNull();
    });
    expect(isFocusable(chartWrappers(container)[0])).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// UserStatsPanel: daily watch-minutes LineChart
// ---------------------------------------------------------------------------
describe('real recharts: UserStatsPanel', () => {
  const totals: WatchTimeTotalsResponse = {
    data: [
      { user_id: 10, username: 'alice', attribution_source: 'dispatcharr', total_watch_seconds: 7200, last_watched: '2026-05-12T10:00:00Z' },
    ],
    meta: { from_iso: null, to_iso: null, group_by: 'total', total_rows: 1 },
    pagination: null,
  };
  const daily: WatchTimeDailyResponse = {
    data: [
      { user_id: 10, username: 'alice', attribution_source: 'dispatcharr', day: '2026-05-10', watch_seconds: 1800 },
      { user_id: 10, username: 'alice', attribution_source: 'dispatcharr', day: '2026-05-11', watch_seconds: 3600 },
      { user_id: 10, username: 'alice', attribution_source: 'dispatcharr', day: '2026-05-12', watch_seconds: 2400 },
    ],
    meta: { from_iso: null, to_iso: null, group_by: 'day', total_rows: 3 },
    pagination: null,
  };
  const breakdown: WatchTimeChannelBreakdownResponse = {
    data: [],
    meta: { from_iso: null, to_iso: null, group_by: 'channel', total_rows: 0 },
    pagination: null,
  };

  beforeEach(() => {
    vi.mocked(api.getWatchTimeByUser).mockImplementation(async ({ groupBy } = {}) =>
      groupBy === 'day' ? daily : totals,
    );
    vi.mocked(api.getWatchTimeForUser).mockResolvedValue(breakdown);
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
  });

  it('renders the daily watch-minutes line chart as real SVG', async () => {
    const { container } = render(<UserStatsPanel />);
    const wrappers = await waitForCharts(container, 1);
    expect(wrappers).toHaveLength(1);
    expectSurface(wrappers[0]);
    expect(seriesCount(wrappers[0], SELECTORS.line)).toBeGreaterThanOrEqual(1);
  });

  // enhancedchannelmanager-x4mom: this chart sits in an aria-hidden container
  // (its data table is the accessible alternative), so it must not be a tab
  // stop: axe aria-hidden-focus.
  it('is not keyboard-focusable, because it is aria-hidden', async () => {
    const { container } = render(<UserStatsPanel />);
    const wrappers = await waitForCharts(container, 1);
    expect(isFocusable(wrappers[0])).toBe(false);
    expect(container.querySelectorAll('[aria-hidden="true"] [tabindex]:not([tabindex="-1"])')).toHaveLength(0);
  });
});

// ---------------------------------------------------------------------------
// ProvidersPanel: buffering LineChart, watch-time BarChart, bitrate LineChart
// ---------------------------------------------------------------------------
describe('real recharts: ProvidersPanel', () => {
  const buffering: ProviderBufferingResponse = {
    data: [
      { provider_id: 1, time_bucket: '2026-05-12T00:00:00Z', buffer_event_count: 5, reconnect_event_count: 0, error_event_count: 0, switch_event_count: 0, total_event_count: 5 },
      { provider_id: 1, time_bucket: '2026-05-13T00:00:00Z', buffer_event_count: 0, reconnect_event_count: 7, error_event_count: 0, switch_event_count: 0, total_event_count: 7 },
      { provider_id: 2, time_bucket: '2026-05-12T00:00:00Z', buffer_event_count: 0, reconnect_event_count: 1, error_event_count: 1, switch_event_count: 0, total_event_count: 2 },
      { provider_id: 2, time_bucket: '2026-05-13T00:00:00Z', buffer_event_count: 0, reconnect_event_count: 0, error_event_count: 1, switch_event_count: 2, total_event_count: 3 },
    ],
    meta: { from_iso: null, to_iso: null, total_rows: 4, window: '7d', bucket: 'day' },
    pagination: null,
  };
  const watchTime: ProviderWatchTimeResponse = {
    data: [
      { provider_id: 1, total_watch_seconds: 7200 },
      { provider_id: 2, total_watch_seconds: 3600 },
      { provider_id: null, total_watch_seconds: 600 },
    ],
    meta: { from_iso: null, to_iso: null, total_rows: 3, window: '7d' },
    pagination: null,
  };
  const heatmap: ProviderHeatmapResponse = {
    data: [
      { provider_id: 1, channel_id: 'ch-a', channel_name: 'Alpha', bytes: 5000, latest_stream_id: 555, latest_stream_name: 'US: TNT' },
    ],
    meta: { from_iso: null, to_iso: null, total_rows: 1, window: '7d', top_n: 50 },
    pagination: null,
  };
  const bitrate: ProviderBitrateResponse = {
    data: [
      { provider_id: 1, time_bucket: '2026-05-12T00:00:00Z', bitrate_bps: 4_500_000 },
      { provider_id: 1, time_bucket: '2026-05-13T00:00:00Z', bitrate_bps: 5_000_000 },
      { provider_id: 2, time_bucket: '2026-05-12T00:00:00Z', bitrate_bps: 2_000_000 },
      { provider_id: 2, time_bucket: '2026-05-13T00:00:00Z', bitrate_bps: 2_500_000 },
    ],
    meta: { from_iso: null, to_iso: null, total_rows: 4, window: '7d', bucket: 'day' },
    pagination: null,
  };
  const accounts = [
    { id: 1, name: 'TopFlix' },
    { id: 2, name: 'StreamHub' },
  ] as unknown as M3UAccount[];

  beforeEach(() => {
    vi.mocked(api.getProvidersBuffering).mockResolvedValue(buffering);
    vi.mocked(api.getProvidersWatchTime).mockResolvedValue(watchTime);
    vi.mocked(api.getProvidersChannelHeatmap).mockResolvedValue(heatmap);
    vi.mocked(api.getProvidersBitrate).mockResolvedValue(bitrate);
    vi.mocked(api.getM3UAccounts).mockResolvedValue(accounts);
  });

  it('renders buffering line, watch-time bar (one bar per provider) and bitrate line as real SVG', async () => {
    const { container } = render(<ProvidersPanel />);
    const wrappers = await waitForCharts(container, 3);
    expect(wrappers).toHaveLength(3);
    const [bufferingChart, watchChart, bitrateChart] = wrappers;

    expectSurface(bufferingChart);
    expect(seriesCount(bufferingChart, SELECTORS.line)).toBeGreaterThanOrEqual(2); // 2 providers

    expectSurface(watchChart);
    expect(seriesCount(watchChart, SELECTORS.bar)).toBe(3); // 1 per provider incl. Unknown

    expectSurface(bitrateChart);
    expect(seriesCount(bitrateChart, SELECTORS.line)).toBeGreaterThanOrEqual(2);
  });

  it('colours each watch-time bar per provider (per-bar fill survives the Cell -> shape migration)', async () => {
    const { container } = render(<ProvidersPanel />);
    const wrappers = await waitForCharts(container, 3);
    const bars = Array.from(wrappers[1].querySelectorAll(SELECTORS.bar));
    expect(bars).toHaveLength(3);
    const fills = bars.map((b) => {
      const shape = b.querySelector('path, rect');
      return shape?.getAttribute('fill');
    });
    for (const f of fills) expect(f).toBeTruthy();
    expect(new Set(fills).size).toBe(3);
  });

  // enhancedchannelmanager-x4mom: all three sit in aria-hidden containers
  // with data tables as the accessible alternative, so none may be a tab stop.
  it('leaves all three charts out of the tab order, because they are aria-hidden', async () => {
    const { container } = render(<ProvidersPanel />);
    const wrappers = await waitForCharts(container, 3);
    for (const w of wrappers) expect(isFocusable(w)).toBe(false);
    expect(container.querySelectorAll('[aria-hidden="true"] [tabindex]:not([tabindex="-1"])')).toHaveLength(0);
  });
});

// ---------------------------------------------------------------------------
// StatsTab: 7-day bandwidth BarChart (custom bar shape) + per-channel
// FFmpeg-speed LineChart (with ReferenceLine) + data-transfer AreaChart
// ---------------------------------------------------------------------------
describe('real recharts: StatsTab', () => {
  function localDateStr(daysAgo: number): string {
    const d = new Date();
    d.setHours(0, 0, 0, 0);
    d.setDate(d.getDate() - daysAgo);
    const mm = String(d.getMonth() + 1).padStart(2, '0');
    const dd = String(d.getDate()).padStart(2, '0');
    return `${d.getFullYear()}-${mm}-${dd}`;
  }

  const bandwidthStats = {
    today: 3_000_000, this_week: 9_000_000, this_month: 9_000_000, this_year: 9_000_000, all_time: 9_000_000,
    today_in: 0, today_out: 0, week_in: 0, week_out: 0, month_in: 0, month_out: 0,
    year_in: 0, year_out: 0, all_time_in: 0, all_time_out: 0,
    today_peak_bitrate_in: 0, today_peak_bitrate_out: 0, week_peak_bitrate_in: 0, week_peak_bitrate_out: 0,
    daily_history: [
      { date: localDateStr(3), bytes_transferred: 2_000_000 },
      { date: localDateStr(2), bytes_transferred: 4_000_000 },
      { date: localDateStr(0), bytes_transferred: 3_000_000 },
    ],
  } as unknown as BandwidthSummary;

  beforeEach(() => {
    vi.mocked(api.getChannels).mockResolvedValue({
      results: [], next: null, count: 0,
    } as unknown as Awaited<ReturnType<typeof api.getChannels>>);
    vi.mocked(api.getStreamProfiles).mockResolvedValue([]);
    vi.mocked(api.getAllLogos).mockResolvedValue([]);
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
    vi.mocked(api.getSystemEvents).mockResolvedValue({
      events: [], count: 0, total: 0, offset: 0, limit: 50,
    } as unknown as Awaited<ReturnType<typeof api.getSystemEvents>>);
    vi.mocked(api.getBandwidthStats).mockResolvedValue(bandwidthStats);
    vi.mocked(api.getTopWatchedChannels).mockResolvedValue([]);
    vi.mocked(api.getEPGGrid).mockResolvedValue([]);
    vi.mocked(api.getEPGData).mockResolvedValue([]);
    vi.mocked(api.getProviderStreamUsage).mockResolvedValue({
      data: [], meta: { total_rows: 0 }, pagination: null,
    });
    vi.mocked(api.getChannelStats).mockResolvedValue({
      count: 1,
      channels: [{
        channel_id: 'uuid-1', channel_name: '300 | TNT', channel_number: 300,
        state: 'streaming', client_count: 1, clients: [],
        ffmpeg_speed: 1.02, total_bytes: 1_000_000,
      }],
    } as unknown as Awaited<ReturnType<typeof api.getChannelStats>>);
  });

  async function renderWithExpandedChannelHistory() {
    const utils = render(<StatsTab />);
    await waitFor(() => {
      expect(utils.container.querySelector('.channel-card')).toBeInTheDocument();
    });
    fireEvent.click(await screen.findByRole('button', { name: /expand channel details/i }));
    // Second poll gives the channel 2 history points, which is the
    // threshold for the performance graphs to render (otherwise placeholders).
    // The Refresh button's accessible name includes its material-icon ligature
    // text ("refresh Refresh"), so match on the primary-action button.
    const refreshButton = (await screen.findAllByRole('button')).find(
      (b) => b.classList.contains('btn-primary') && /Refresh/.test(b.textContent ?? ''),
    );
    expect(refreshButton).toBeDefined();
    fireEvent.click(refreshButton!);
    await waitFor(() => {
      expect(utils.container.querySelector('.channel-graphs .recharts-wrapper')).not.toBeNull();
    });
    return utils;
  }

  it('renders the 7-day bandwidth bar chart with the custom bar shape', async () => {
    const { container } = render(<StatsTab />);
    await waitFor(() => {
      expect(container.querySelector('.bandwidth-chart .recharts-wrapper')).not.toBeNull();
    });
    const wrapper = container.querySelector<HTMLElement>('.bandwidth-chart .recharts-wrapper')!;
    expectSurface(wrapper);
    expect(seriesCount(wrapper, SELECTORS.bar)).toBe(7);
    // CustomBar draws a <path> for non-empty days (3 days have data).
    expect(wrapper.querySelectorAll(`${SELECTORS.bar} path`).length).toBe(3);
  });

  it('renders the FFmpeg-speed line chart (with 1.0x reference line) and the data-transfer area chart', async () => {
    const { container } = await renderWithExpandedChannelHistory();
    const wrappers = Array.from(
      container.querySelectorAll<HTMLElement>('.channel-graphs .recharts-wrapper'),
    );
    expect(wrappers).toHaveLength(2);
    const [speed, transfer] = wrappers;

    expectSurface(speed);
    expect(seriesCount(speed, SELECTORS.line)).toBe(1);
    expect(seriesCount(speed, SELECTORS.refLine)).toBe(1);

    expectSurface(transfer);
    expect(seriesCount(transfer, SELECTORS.area)).toBe(1);
  });

  it('makes the bandwidth, speed and transfer charts keyboard-focusable (accessibilityLayer)', async () => {
    const { container } = await renderWithExpandedChannelHistory();
    await waitFor(() => {
      expect(container.querySelector('.bandwidth-chart .recharts-wrapper')).not.toBeNull();
    });
    // Visible charts only: the aria-hidden ones are deliberately out of the
    // tab order (enhancedchannelmanager-x4mom).
    const all = chartWrappers(container).filter(w => !w.closest('[aria-hidden="true"]'));
    // bandwidth bar + speed line + transfer area (+ any from nested panels)
    expect(all.length).toBeGreaterThanOrEqual(3);
    for (const w of all) expect(isFocusable(w)).toBe(true);
  });
});

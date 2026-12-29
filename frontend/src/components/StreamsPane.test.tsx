/**
 * Tests for StreamsPane category headers (bead enhancedchannelmanager-09x38.5).
 *
 * The Streams pane used to render ~90+ provider stream groups as one flat
 * alphabetical accordion. These tests lock in the collapsible category
 * layer added on top: categories are derived from the group-name prefix
 * convention (see utils/streamGroupCategories.ts), default to collapsed,
 * persist their expand/collapse state per session in localStorage, and
 * auto-surface while a search is active.
 */
import { describe, it, expect, vi, beforeEach, beforeAll, afterEach, afterAll } from 'vitest';
import { useState } from 'react';
import { render, screen, within, fireEvent, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { StreamsPane } from './StreamsPane';
import { NotificationProvider } from '../contexts/NotificationContext';
import { server } from '../test/mocks/server';
import { tabUntil } from '../test/utils/keyboardNav';
import type { Stream, StreamGroupInfo, M3UAccount, Channel, ChannelGroup } from '../types';

function makeStream(overrides: Partial<Stream> & { id: number; name: string; channel_group_name: string }): Stream {
  const defaults: Stream = {
    id: overrides.id,
    name: overrides.name,
    url: 'http://example.com/stream.m3u8',
    m3u_account: 1,
    logo_url: null,
    tvg_id: null,
    channel_group: null,
    channel_group_name: overrides.channel_group_name,
    is_custom: false,
  };
  return { ...defaults, ...overrides };
}

// Live naming-convention sample (bead 09x38.5 field-value survey):
// "CA | ..." / "CA| ..." both fold into category "CA"; "US" and "USA" stay
// distinct; "Default Group" has no delimiter and falls into "Other".
const STREAMS: Stream[] = [
  makeStream({ id: 1, name: 'CA Documentary Stream 1', channel_group_name: 'CA | Documentary' }),
  makeStream({ id: 2, name: 'CA Kids Stream 1', channel_group_name: 'CA| KIDS EN' }),
  makeStream({ id: 3, name: 'UK Sports Stream 1', channel_group_name: 'UK | Sports' }),
  makeStream({ id: 4, name: 'US News Stream 1', channel_group_name: 'US | News' }),
  makeStream({ id: 5, name: 'Default Stream 1', channel_group_name: 'Default Group' }),
];

const STREAM_GROUPS: StreamGroupInfo[] = [
  { name: 'CA | Documentary', count: 1 },
  { name: 'CA| KIDS EN', count: 1 },
  { name: 'UK | Sports', count: 1 },
  { name: 'US | News', count: 1 },
  { name: 'Default Group', count: 1 },
];

const PROVIDERS: M3UAccount[] = [];

function renderPane(overrides: Partial<React.ComponentProps<typeof StreamsPane>> = {}) {
  return render(
    <NotificationProvider>
    <StreamsPane
      streams={STREAMS}
      providers={PROVIDERS}
      streamGroups={STREAM_GROUPS}
      searchTerm=""
      onSearchChange={vi.fn()}
      providerFilter={null}
      onProviderFilterChange={vi.fn()}
      groupFilter={null}
      onGroupFilterChange={vi.fn()}
      loading={false}
      onGroupExpand={vi.fn()}
      {...overrides}
    />
    </NotificationProvider>
  );
}

beforeEach(() => {
  localStorage.clear();
});

describe('StreamsPane category headers', () => {
  it('groups stream groups under category headers derived from the name prefix', () => {
    renderPane();
    expect(screen.getByRole('button', { name: /^CA/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^UK/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^US/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Other/ })).toBeInTheDocument();
  });

  it('shows the group count on each category header', () => {
    renderPane();
    // "CA" category has 2 groups (CA | Documentary, CA| KIDS EN)
    const caHeader = screen.getByRole('button', { name: /^CA/ });
    expect(within(caHeader).getByText('2')).toBeInTheDocument();
  });

  it('defaults to collapsed: group headers are not rendered until the category is expanded', () => {
    renderPane();
    expect(screen.queryByText('CA | Documentary')).not.toBeInTheDocument();
    expect(screen.queryByText('UK | Sports')).not.toBeInTheDocument();
  });

  it('expands a category on click, revealing its groups, and sets aria-expanded', async () => {
    const user = userEvent.setup();
    renderPane();
    const caHeader = screen.getByRole('button', { name: /^CA/ });
    expect(caHeader).toHaveAttribute('aria-expanded', 'false');

    await user.click(caHeader);

    expect(caHeader).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText('CA | Documentary')).toBeInTheDocument();
    expect(screen.getByText('CA| KIDS EN')).toBeInTheDocument();
    // A sibling category stays collapsed
    expect(screen.queryByText('UK | Sports')).not.toBeInTheDocument();
  });

  it('collapses an expanded category back on a second click', async () => {
    const user = userEvent.setup();
    renderPane();
    const caHeader = screen.getByRole('button', { name: /^CA/ });

    await user.click(caHeader);
    expect(screen.getByText('CA | Documentary')).toBeInTheDocument();

    await user.click(caHeader);
    expect(caHeader).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('CA | Documentary')).not.toBeInTheDocument();
  });

  it('persists category expand state to localStorage across remounts', async () => {
    const user = userEvent.setup();
    const { unmount } = renderPane();
    await user.click(screen.getByRole('button', { name: /^UK/ }));
    expect(screen.getByText('UK | Sports')).toBeInTheDocument();
    unmount();

    renderPane();
    // Re-rendered from scratch: UK should already be expanded from storage,
    // CA should still be collapsed.
    expect(screen.getByText('UK | Sports')).toBeInTheDocument();
    expect(screen.queryByText('CA | Documentary')).not.toBeInTheDocument();
  });

  it('auto-expands categories while a search is active, without persisting that override', () => {
    const { rerender } = renderPane({ searchTerm: 'Documentary' });
    // Search narrows groupedStreams to the matching group only; its
    // category should be auto-visible with no click required.
    expect(screen.getByText('CA | Documentary')).toBeInTheDocument();

    // Clearing the search restores the default collapsed state -- the
    // auto-expand during search must not have written to localStorage.
    rerender(
      <NotificationProvider>
      <StreamsPane
        streams={STREAMS}
        providers={PROVIDERS}
        streamGroups={STREAM_GROUPS}
        searchTerm=""
        onSearchChange={vi.fn()}
        providerFilter={null}
        onProviderFilterChange={vi.fn()}
        groupFilter={null}
        onGroupFilterChange={vi.fn()}
        loading={false}
        onGroupExpand={vi.fn()}
      />
      </NotificationProvider>
    );
    expect(screen.queryByText('CA | Documentary')).not.toBeInTheDocument();
  });

  it('applies categorization to the already-filtered (group-filtered) visible set', () => {
    renderPane({ selectedStreamGroups: ['UK | Sports'], onSelectedStreamGroupsChange: vi.fn() });
    // Only the UK category should exist -- CA/US/Other groups are filtered
    // out upstream before categorization ever sees them.
    expect(screen.getByRole('button', { name: /^UK/ })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^CA/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^US/ })).not.toBeInTheDocument();
  });
});

describe('StreamsPane source inventory row contract (enhancedchannelmanager-2896r.12)', () => {
  it('renders supported group and row handles only in Edit Mode with accessible instructions', async () => {
    const user = userEvent.setup();
    const normal = renderPane({ onBulkCreateFromGroup: vi.fn(), isEditMode: false });
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));
    expect(normal.container.querySelector('.group-drag-handle')).not.toBeInTheDocument();
    expect(normal.container.querySelector('.drag-handle')).not.toBeInTheDocument();
    normal.unmount();

    const edit = renderPane({ onBulkCreateFromGroup: vi.fn(), isEditMode: true });
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));
    expect(edit.container.querySelector('.group-drag-handle')).toHaveAttribute(
      'aria-label',
      'Drag stream group CA | Documentary to Channels pane to create channels',
    );
    expect(edit.container.querySelector('.group-drag-handle .material-icons')).toHaveTextContent('drag_indicator');
    expect(edit.container.querySelector('.drag-handle')).toHaveAttribute(
      'aria-label',
      'Drag inventory stream CA Documentary Stream 1 to assign it to a channel',
    );
    expect(edit.container.querySelector('.drag-handle')).toHaveTextContent('⋮⋮');
  });

  it('assigns an inventory row by keyboard with pickup, destination movement, drop, and announcements', async () => {
    const user = userEvent.setup();
    const onBulkAddToChannel = vi.fn();
    renderPane({
      isEditMode: true,
      channels: [
        {
          id: 41, name: 'Alpha', channel_number: 1, channel_group_id: 10, streams: [],
          logo_id: null, tvg_id: null, tvc_guide_stationid: null, epg_data_id: null,
          stream_profile_id: null, uuid: 'alpha', auto_created: false,
          auto_created_by: null, auto_created_by_name: null,
        },
        {
          id: 42, name: 'Beta', channel_number: 2, channel_group_id: 10, streams: [],
          logo_id: null, tvg_id: null, tvc_guide_stationid: null, epg_data_id: null,
          stream_profile_id: null, uuid: 'beta', auto_created: false,
          auto_created_by: null, auto_created_by_name: null,
        },
      ] satisfies Channel[],
      onBulkAddToChannel,
    });
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));
    const handle = screen.getByRole('button', {
      name: 'Drag inventory stream CA Documentary Stream 1 to assign it to a channel',
    });
    handle.focus();
    await user.keyboard(' ');
    expect(screen.getByRole('status')).toHaveTextContent(/Picked up inventory stream CA Documentary Stream 1/);
    const destinations = screen.getByRole('menu', { name: 'Choose channel destination' });
    await waitFor(() => expect(within(destinations).getByRole('menuitem', { name: /Alpha/ })).toHaveFocus());
    await user.keyboard('{ArrowDown}{Enter}');
    expect(onBulkAddToChannel).toHaveBeenCalledWith([1], 42);
    expect(screen.getByRole('status')).toHaveTextContent(/Dropped inventory stream CA Documentary Stream 1 on channel Beta/);
    await waitFor(() => expect(handle).toHaveFocus());
  });

  it('creates channels from an inventory group by keyboard and supports Escape cancellation', async () => {
    const user = userEvent.setup();
    const onKeyboardCreateFromGroup = vi.fn();
    function KeyboardGroupHarness() {
      const [trigger, setTrigger] = useState<{ names: string[]; targetGroupId: number } | null>(null);
      return (
        <StreamsPane
          streams={STREAMS}
          providers={PROVIDERS}
          streamGroups={STREAM_GROUPS}
          searchTerm=""
          onSearchChange={vi.fn()}
          providerFilter={null}
          onProviderFilterChange={vi.fn()}
          groupFilter={null}
          onGroupFilterChange={vi.fn()}
          loading={false}
          onGroupExpand={vi.fn()}
          isEditMode
          channelGroups={[{ id: 10, name: 'News', channel_count: 0 }]}
          onBulkCreateFromGroup={vi.fn()}
          onKeyboardCreateFromGroup={(names, streamIds, targetGroupId) => {
            onKeyboardCreateFromGroup(names, streamIds, targetGroupId);
            setTrigger({ names, targetGroupId: targetGroupId! });
          }}
          externalTriggerGroupNames={trigger?.names ?? null}
          externalTriggerTargetGroupId={trigger?.targetGroupId ?? null}
          onExternalTriggerHandled={() => setTrigger(null)}
        />
      );
    }
    render(
      <NotificationProvider>
        <KeyboardGroupHarness />
      </NotificationProvider>,
    );
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));
    const handle = screen.getByRole('button', {
      name: 'Drag stream group CA | Documentary to Channels pane to create channels',
    });
    handle.focus();
    await user.keyboard('{Enter}');
    const destinations = screen.getByRole('menu', { name: 'Choose channel group destination' });
    await waitFor(() => expect(within(destinations).getByRole('menuitem', { name: /News/ })).toHaveFocus());
    await user.keyboard('{Escape}');
    expect(onKeyboardCreateFromGroup).not.toHaveBeenCalled();
    expect(screen.getByRole('status')).toHaveTextContent(/Cancelled dragging stream group CA \| Documentary/);
    await waitFor(() => expect(handle).toHaveFocus());

    await user.keyboard('{Enter}');
    await waitFor(() =>
      expect(screen.getByRole('menu', { name: 'Choose channel group destination' })
        .querySelector('[role="menuitem"]')).toHaveFocus(),
    );
    await user.keyboard('{Enter}');
    expect(onKeyboardCreateFromGroup).toHaveBeenCalledWith(['CA | Documentary'], [1], 10);
    expect(screen.getByRole('status')).toHaveTextContent(/Dropped stream group CA \| Documentary on channel group News/);
    expect(handle).not.toHaveFocus();

    const dialog = await screen.findByRole('dialog', {
      name: 'Create Channels from "CA | Documentary"',
    });
    expect(within(dialog).getByText('"News"')).toBeInTheDocument();
    await waitFor(() => expect(dialog).toContainElement(document.activeElement as HTMLElement | null));
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(handle).toHaveFocus());
  });

  it('keeps stable artwork, flexible identity, then fixed actions and renders no health noise', async () => {
    const user = userEvent.setup();
    renderPane({
      streams: [
        makeStream({
          id: 40,
          name: 'A deliberately long inventory identity that must ellipsize before its actions',
          channel_group_name: 'US | News',
          logo_url: null,
          is_stale: true,
          is_catchup: true,
          catchup_days: 7,
        }),
      ],
      streamGroups: [{ name: 'US | News', count: 1 }],
    });
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));
    const row = screen.getByText(/A deliberately long inventory identity/).closest('.stream-item')!;
    const children = [...row.children];
    expect(children.map((child) => child.className)).toEqual([
      'stream-artwork-slot', 'stream-info', 'stream-actions',
    ]);
    expect(row.querySelector('.stream-logo')).not.toBeInTheDocument();
    expect(row.querySelector('.stream-artwork-slot .material-icons')).not.toBeInTheDocument();
    expect(row.querySelector('.meta-tag')).not.toBeInTheDocument();
    expect(row).not.toHaveClass('is-stale');
    expect(within(row as HTMLElement).getAllByRole('button').map((button) => button.getAttribute('aria-label')))
      .toEqual(['Preview stream in browser', 'Open in VLC', 'Copy stream URL']);
  });
});

describe('StreamsPane inventory count semantics', () => {
  it('labels the provider-wide total when no result search or group filter is active', () => {
    renderPane({
      streams: STREAMS.slice(0, 1),
      streamGroups: [{ name: 'CA | Documentary', count: 87 }],
    });
    expect(screen.getByLabelText('87 total streams')).toHaveTextContent('87');
  });

  it('uses the current server-search result set instead of the provider-wide total', () => {
    renderPane({
      searchTerm: 'documentary',
      streams: STREAMS.slice(0, 1),
      streamGroups: [{ name: 'CA | Documentary', count: 87 }],
    });
    expect(screen.getByLabelText('1 matching stream')).toHaveTextContent('1');
    expect(screen.queryByLabelText('87 total streams')).toBeNull();
  });

  it('uses the server matching total when the loaded page is capped', () => {
    renderPane({
      searchTerm: 'documentary',
      streams: Array.from({ length: 500 }, (_, index) => makeStream({
        id: index + 100,
        name: `Documentary ${index + 1}`,
        channel_group_name: 'CA | Documentary',
      })),
      matchingTotal: 650,
    });
    expect(screen.getByLabelText('650 matching streams')).toHaveTextContent('650');
  });

  it('sums only selected inventory groups and returns to total when cleared', () => {
    const { rerender } = renderPane({
      selectedStreamGroups: ['CA | Documentary', 'UK | Sports'],
      onSelectedStreamGroupsChange: vi.fn(),
      streamGroups: [
        { name: 'CA | Documentary', count: 12 },
        { name: 'UK | Sports', count: 8 },
        { name: 'US | News', count: 50 },
      ],
    });
    expect(screen.getByLabelText('20 filtered streams')).toHaveTextContent('20');

    rerender(
      <NotificationProvider>
      <StreamsPane
        streams={STREAMS}
        providers={PROVIDERS}
        streamGroups={[
          { name: 'CA | Documentary', count: 12 },
          { name: 'UK | Sports', count: 8 },
          { name: 'US | News', count: 50 },
        ]}
        searchTerm=""
        onSearchChange={vi.fn()}
        providerFilter={null}
        onProviderFilterChange={vi.fn()}
        groupFilter={null}
        onGroupFilterChange={vi.fn()}
        loading={false}
        selectedStreamGroups={[]}
        onSelectedStreamGroupsChange={vi.fn()}
      />
      </NotificationProvider>,
    );
    expect(screen.getByLabelText('70 total streams')).toHaveTextContent('70');
  });
});

describe('StreamsPane stale streams (bead enhancedchannelmanager-po78p / GH #696)', () => {
  const STALE_STREAMS: Stream[] = [
    makeStream({ id: 101, name: 'Stale Stream', channel_group_name: 'UK | Sports', is_stale: true, last_seen: '2026-07-01T00:00:00Z' }),
    makeStream({ id: 102, name: 'Fresh Stream', channel_group_name: 'UK | Sports', is_stale: false }),
    makeStream({ id: 103, name: 'Healthy Group Stream', channel_group_name: 'US | News', is_stale: false }),
  ];
  const STALE_STREAM_GROUPS: StreamGroupInfo[] = [
    { name: 'UK | Sports', count: 2 },
    { name: 'US | News', count: 1 },
  ];

  function renderStalePane(overrides: Partial<React.ComponentProps<typeof StreamsPane>> = {}) {
    return renderPane({
      streams: STALE_STREAMS,
      streamGroups: STALE_STREAM_GROUPS,
      ...overrides,
    });
  }

  it('does not render a stale-count pill on a group header with no stale streams', async () => {
    const user = userEvent.setup();
    renderStalePane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    const usHeader = screen.getByText('US | News').closest('.stream-group-header');
    expect(usHeader).not.toBeNull();
    expect((usHeader as HTMLElement).querySelector('.group-stale-count')).not.toBeInTheDocument();
  });

  it('renders no stale-count warning on inventory group headers', async () => {
    const user = userEvent.setup();
    renderStalePane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    const ukHeader = screen.getByText('UK | Sports').closest('.stream-group-header');
    expect(ukHeader).not.toBeNull();
    expect((ukHeader as HTMLElement).querySelector('.group-stale-count')).not.toBeInTheDocument();
  });

  it('does not render per-row STALE badges in source inventory', async () => {
    const user = userEvent.setup();
    renderStalePane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    const staleRow = screen.getByText('Stale Stream').closest('.stream-item');
    const freshRow = screen.getByText('Fresh Stream').closest('.stream-item');
    expect(staleRow).not.toBeNull();
    expect(freshRow).not.toBeNull();
    expect(within(staleRow as HTMLElement).queryByText('STALE')).not.toBeInTheDocument();
    expect(within(freshRow as HTMLElement).queryByText('STALE')).not.toBeInTheDocument();
  });

  it('does not apply assigned-health styling to source inventory rows', async () => {
    const user = userEvent.setup();
    renderStalePane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    const staleRow = screen.getByText('Stale Stream').closest('.stream-item');
    const freshRow = screen.getByText('Fresh Stream').closest('.stream-item');
    expect(staleRow).not.toHaveClass('is-stale');
    expect(freshRow).not.toHaveClass('is-stale');
  });

  it('keeps last-seen warning detail out of source inventory rows', async () => {
    const user = userEvent.setup();
    renderStalePane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    expect(screen.queryByText('STALE')).not.toBeInTheDocument();
    expect(screen.queryByTitle(expect.stringContaining('2026-07-01T00:00:00Z'))).not.toBeInTheDocument();
  });
});

describe('StreamsPane create-in menu replaces the right-click context menu (bead enhancedchannelmanager-zwhw4)', () => {
  const CHANNEL_GROUPS: ChannelGroup[] = [
    { id: 10, name: 'Entertainment', channel_count: 0 },
    { id: 11, name: 'Sports TV', channel_count: 0 },
    { id: 12, name: 'Disabled Group', channel_count: 0 },
  ];

  function renderEditPane(overrides: Partial<React.ComponentProps<typeof StreamsPane>> = {}) {
    return renderPane({
      isEditMode: true,
      onBulkCreateFromGroup: vi.fn(),
      channelGroups: CHANNEL_GROUPS,
      // Group 12 is deliberately NOT enabled — the menu must not offer it.
      selectedChannelGroups: [10, 11],
      ...overrides,
    });
  }

  async function expandAndSelect(user: ReturnType<typeof userEvent.setup>, streamNames: string[]) {
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));
    for (const name of streamNames) {
      await user.click(screen.getByRole('checkbox', { name: `Select stream ${name}` }));
    }
  }

  it('right-clicking a stream row spawns no custom context menu', async () => {
    const user = userEvent.setup();
    renderEditPane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    const row = screen.getByText('US News Stream 1').closest('.stream-item');
    expect(row).not.toBeNull();
    fireEvent.contextMenu(row!);

    expect(document.querySelector('.streams-context-menu')).toBeNull();
    expect(document.querySelector('.streams-context-submenu')).toBeNull();
  });

  it('right-clicking a group header spawns no custom context menu', async () => {
    const user = userEvent.setup();
    renderEditPane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    const header = screen.getByText('US | News').closest('.stream-group-header');
    expect(header).not.toBeNull();
    fireEvent.contextMenu(header!);

    expect(document.querySelector('.streams-context-menu')).toBeNull();
    expect(document.querySelector('.streams-context-submenu')).toBeNull();
  });

  it('renders each stream selector as a semantic checkbox exposing aria-checked state', async () => {
    const user = userEvent.setup();
    renderEditPane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    const selector = screen.getByRole('checkbox', { name: 'Select stream US News Stream 1' });
    expect(selector.tagName).toBe('BUTTON');
    expect(selector).not.toBeChecked();

    await user.click(selector);
    expect(selector).toBeChecked();

    await user.click(selector);
    expect(selector).not.toBeChecked();
  });

  it('supports the full keyboard-only single-stream flow: Tab to selector, Space selects, Create in… reachable and activatable', async () => {
    const user = userEvent.setup();
    renderEditPane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    // Tab from the toolbar to the stream's selector — no pointer involved.
    const selector = screen.getByRole('checkbox', { name: 'Select stream US News Stream 1' });
    await tabUntil(user, () => document.activeElement === selector);
    expect(selector).not.toBeChecked();

    // Space toggles the selection and updates aria-checked.
    await user.keyboard(' ');
    expect(selector).toBeChecked();

    // The selection strip appears; Shift+Tab back up to the Create in…
    // trigger (it precedes the list in DOM order) and open it with Enter.
    const trigger = screen.getByRole('button', { name: 'Create in…' });
    await tabUntil(user, () => document.activeElement === trigger, { shift: true });
    await user.keyboard('{Enter}');

    // Panel auto-focuses the filter; ArrowDown walks Entertainment →
    // Sports TV → pinned "Create in new group…", Enter activates it.
    await waitFor(() =>
      expect(screen.getByRole('textbox', { name: /filter groups/i })).toHaveFocus()
    );
    await user.keyboard('{ArrowDown}{ArrowDown}{ArrowDown}');
    expect(screen.getByRole('button', { name: 'Create in new group…' })).toHaveFocus();
    await user.keyboard('{Enter}');

    // The bulk-create modal opens preset to the new-group option — the
    // whole replacement flow completed without a single pointer event on
    // the selection surface.
    expect(
      screen.getByRole('heading', { name: /Create Channel from 1 Selected Stream/i })
    ).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /Create new group/i })).toBeChecked();
  });

  it('offers only the ENABLED channel groups in the Create in… chooser', async () => {
    const user = userEvent.setup();
    renderEditPane();
    await expandAndSelect(user, ['US News Stream 1']);

    await user.click(screen.getByRole('button', { name: 'Create in…' }));

    expect(screen.getByRole('button', { name: 'Entertainment' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Sports TV' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Disabled Group' })).not.toBeInTheDocument();
  });

  it('multi-stream Create in… <group> opens the bulk-create modal preset to that group', async () => {
    const user = userEvent.setup();
    renderEditPane();
    await expandAndSelect(user, ['US News Stream 1', 'UK Sports Stream 1']);

    await user.click(screen.getByRole('button', { name: 'Create in…' }));
    await user.click(screen.getByRole('button', { name: 'Entertainment' }));

    expect(
      screen.getByRole('heading', { name: /Create Channels from 2 Selected Streams/i })
    ).toBeInTheDocument();
    // The Channel Group section's collapsed summary shows the preset target
    // group — proof the chosen group id was wired through (groupOption
    // 'existing' + selectedGroupId 10).
    expect(screen.getByText('"Entertainment"')).toBeInTheDocument();
  });

  it('Create in new group… opens the bulk-create modal with the new-group option expanded and selected', async () => {
    const user = userEvent.setup();
    renderEditPane();
    await expandAndSelect(user, ['US News Stream 1', 'UK Sports Stream 1']);

    await user.click(screen.getByRole('button', { name: 'Create in…' }));
    await user.click(screen.getByRole('button', { name: 'Create in new group…' }));

    expect(
      screen.getByRole('heading', { name: /Create Channels from 2 Selected Streams/i })
    ).toBeInTheDocument();
    // groupOption 'new' + channelGroupExpanded: the radio is pre-selected
    // and the new-group name input is immediately visible.
    expect(screen.getByRole('radio', { name: /Create new group/i })).toBeChecked();
    expect(screen.getByPlaceholderText('New group name')).toBeInTheDocument();
  });

  describe('single-stream dedup intercept (BD-I, ADR-008 §D1)', () => {
    beforeAll(() => server.listen({ onUnhandledRequest: 'bypass' }));
    afterEach(() => server.resetHandlers());
    afterAll(() => server.close());

    it('routes a single-stream Create in… <group> through the dedup candidates lookup before the modal', async () => {
      const candidatesSpy = vi.fn();
      server.use(
        http.get('/api/channel-merges/candidates', ({ request }) => {
          const url = new URL(request.url);
          candidatesSpy(url.searchParams.get('stream_name'), url.searchParams.get('group_id'));
          return HttpResponse.json({
            stream_name: 'US News Stream 1',
            candidates: [],
            total: 0,
            page: 1,
            page_size: 1,
            total_pages: 0,
          });
        })
      );
      const user = userEvent.setup();
      renderEditPane();
      await expandAndSelect(user, ['US News Stream 1']);

      await user.click(screen.getByRole('button', { name: 'Create in…' }));
      await user.click(screen.getByRole('button', { name: 'Sports TV' }));

      await waitFor(() => expect(candidatesSpy).toHaveBeenCalledTimes(1));
      expect(candidatesSpy).toHaveBeenCalledWith('US News Stream 1', '11');
      // Empty candidate list falls through to the bulk-create modal.
      expect(
        await screen.findByRole('heading', { name: /Create Channel from 1 Selected Stream/i })
      ).toBeInTheDocument();
    });

    /**
     * bead enhancedchannelmanager-ok8tj. A doc tester created channels from
     * two streams into a group already holding a similarly-named channel, saw
     * no StreamDedupModal, and could not tell whether nothing had cleared the
     * confidence threshold or the feature had not run. It had not run: the
     * check is single-stream only. These tests pin every outcome as something
     * the operator can read.
     */
    describe('outcome is legible to the operator (bead enhancedchannelmanager-ok8tj)', () => {
      it('says the duplicate check did not run for a multi-stream selection', async () => {
        const candidatesSpy = vi.fn();
        server.use(
          http.get('/api/channel-merges/candidates', () => {
            candidatesSpy();
            return HttpResponse.json({
              stream_name: '', candidates: [], total: 0, page: 1, page_size: 1, total_pages: 0,
            });
          })
        );
        const user = userEvent.setup();
        renderEditPane();
        await expandAndSelect(user, ['US News Stream 1', 'UK Sports Stream 1']);

        await user.click(screen.getByRole('button', { name: 'Create in…' }));
        await user.click(screen.getByRole('button', { name: 'Sports TV' }));

        expect(await screen.findByText('Duplicate check skipped')).toBeInTheDocument();
        expect(
          screen.getByText(/runs on a single-stream selection only/i)
        ).toBeInTheDocument();
        expect(candidatesSpy).not.toHaveBeenCalled();
      });

      it('says nothing matched when the single-stream lookup returns no candidate', async () => {
        server.use(
          http.get('/api/channel-merges/candidates', () =>
            HttpResponse.json({
              stream_name: 'US News Stream 1',
              candidates: [], total: 0, page: 1, page_size: 1, total_pages: 0,
            })
          )
        );
        const user = userEvent.setup();
        renderEditPane();
        await expandAndSelect(user, ['US News Stream 1']);

        await user.click(screen.getByRole('button', { name: 'Create in…' }));
        await user.click(screen.getByRole('button', { name: 'Sports TV' }));

        expect(await screen.findByText('No duplicate found')).toBeInTheDocument();
        expect(screen.getByText(/close enough to "US News Stream 1"/i)).toBeInTheDocument();
      });

      it('says the check was unavailable when the candidates lookup fails', async () => {
        server.use(
          http.get('/api/channel-merges/candidates', () =>
            HttpResponse.json({ detail: 'boom' }, { status: 500 })
          )
        );
        const user = userEvent.setup();
        renderEditPane();
        await expandAndSelect(user, ['US News Stream 1']);

        await user.click(screen.getByRole('button', { name: 'Create in…' }));
        await user.click(screen.getByRole('button', { name: 'Sports TV' }));

        expect(await screen.findByText('Duplicate check unavailable')).toBeInTheDocument();
      });

      it('says nothing at all when a candidate is found — the modal is the message', async () => {
        server.use(
          http.get('/api/channel-merges/candidates', () =>
            HttpResponse.json({
              stream_name: 'US News Stream 1',
              candidates: [
                { channel_id: '77', channel_name: 'US News', confidence: 1.0 },
              ],
              total: 1, page: 1, page_size: 1, total_pages: 1,
            })
          )
        );
        const user = userEvent.setup();
        renderEditPane();
        await expandAndSelect(user, ['US News Stream 1']);

        await user.click(screen.getByRole('button', { name: 'Create in…' }));
        await user.click(screen.getByRole('button', { name: 'Sports TV' }));

        expect(
          await screen.findByRole('heading', { name: /Stream matches an existing channel/i })
        ).toBeInTheDocument();
        expect(screen.queryByText('No duplicate found')).not.toBeInTheDocument();
        expect(screen.queryByText('Duplicate check skipped')).not.toBeInTheDocument();
      });

      /**
       * PIN, not a red-proven regression test: the lookup already sent the raw
       * stream name and always did. It is pinned because bead e9e5o made the
       * Create Channels dialog's normalization toggle change the SUBMITTED
       * name, and an operator must not lose dedup protection by turning
       * normalization off. The lookup runs before that dialog exists, on the
       * provider name, so the toggle cannot reach it — this test fails if a
       * later change routes a normalized name into the lookup.
       */
      it('PIN: looks the candidate up under the RAW provider name, independent of any normalization', async () => {
        const candidatesSpy = vi.fn();
        server.use(
          http.get('/api/channel-merges/candidates', ({ request }) => {
            candidatesSpy(new URL(request.url).searchParams.get('stream_name'));
            return HttpResponse.json({
              stream_name: 'US News Stream 1',
              candidates: [], total: 0, page: 1, page_size: 1, total_pages: 0,
            });
          })
        );
        const user = userEvent.setup();
        renderEditPane();
        await expandAndSelect(user, ['US News Stream 1']);

        await user.click(screen.getByRole('button', { name: 'Create in…' }));
        await user.click(screen.getByRole('button', { name: 'Sports TV' }));

        await waitFor(() => expect(candidatesSpy).toHaveBeenCalledWith('US News Stream 1'));
      });
    });
  });
});

describe('StreamsPane group select-all tri-state (round-2 review of bead enhancedchannelmanager-s8xpd)', () => {
  // The zwhw4 pass gave the row-level selector role="checkbox" +
  // aria-checked but left the group-header select-all on a boolean
  // aria-pressed, which announces "none selected" and "some selected"
  // identically even though the glyph already shows an indeterminate
  // state. This block proves the tri-state fix: role="checkbox" +
  // aria-checked={true|false|'mixed'}, plus the same nesting-conflict fix
  // ChannelsPane got -- the select-all button is a sibling of the
  // expand/collapse toggle, not nested inside it, so it's reachable in the
  // real tab order on its own.
  const GROUP_SELECT_STREAMS: Stream[] = [
    makeStream({ id: 501, name: 'US News Stream A', channel_group_name: 'US | News' }),
    makeStream({ id: 502, name: 'US News Stream B', channel_group_name: 'US | News' }),
  ];
  const GROUP_SELECT_STREAM_GROUPS: StreamGroupInfo[] = [{ name: 'US | News', count: 2 }];

  function renderGroupSelectPane(overrides: Partial<React.ComponentProps<typeof StreamsPane>> = {}) {
    return renderPane({
      streams: GROUP_SELECT_STREAMS,
      streamGroups: GROUP_SELECT_STREAM_GROUPS,
      isEditMode: true,
      onBulkCreateFromGroup: vi.fn(),
      ...overrides,
    });
  }

  it('renders the group select-all as aria-checked="mixed" when only some streams in the group are selected', async () => {
    const user = userEvent.setup();
    renderGroupSelectPane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    const groupSelector = screen.getByRole('checkbox', { name: 'Select all streams in group' });
    expect(groupSelector).toHaveAttribute('aria-checked', 'false');

    await user.click(screen.getByRole('checkbox', { name: 'Select stream US News Stream A' }));

    expect(groupSelector).toHaveAttribute('aria-checked', 'mixed');
    expect(groupSelector).toHaveClass('group-selection-checkbox');
  });

  it('reaches and activates the group select-all via Tab + Space, zero pointer events', async () => {
    const user = userEvent.setup();
    renderGroupSelectPane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    const groupSelector = screen.getByRole('checkbox', { name: 'Select all streams in group' });
    expect(groupSelector).toHaveAttribute('aria-checked', 'false');

    // Tab from the toolbar to the group selector -- no pointer involved.
    // Proves the button is in the real tab order as a sibling of the
    // expand/collapse toggle, not nested inside it.
    await tabUntil(user, () => document.activeElement === groupSelector);

    await user.keyboard(' ');
    expect(screen.getByRole('checkbox', { name: 'Deselect all streams in group' })).toHaveAttribute(
      'aria-checked',
      'true',
    );
  });
});

describe('StreamsPane catch-up badge (bead enhancedchannelmanager-sy1sz)', () => {
  const CATCHUP_STREAMS: Stream[] = [
    makeStream({ id: 201, name: 'Catchup Stream', channel_group_name: 'UK | Sports', is_catchup: true, catchup_days: 7 }),
    makeStream({ id: 202, name: 'Plain Stream', channel_group_name: 'UK | Sports', is_catchup: false, catchup_days: 5 }),
  ];
  const CATCHUP_STREAM_GROUPS: StreamGroupInfo[] = [
    { name: 'UK | Sports', count: 2 },
  ];

  function renderCatchupPane(overrides: Partial<React.ComponentProps<typeof StreamsPane>> = {}) {
    return renderPane({
      streams: CATCHUP_STREAMS,
      streamGroups: CATCHUP_STREAM_GROUPS,
      ...overrides,
    });
  }

  it('keeps catch-up status badges out of source inventory rows', async () => {
    const user = userEvent.setup();
    renderCatchupPane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    const catchupRow = screen.getByText('Catchup Stream').closest('.stream-item');
    const plainRow = screen.getByText('Plain Stream').closest('.stream-item');
    expect(catchupRow).not.toBeNull();
    expect(plainRow).not.toBeNull();

    const badge = (catchupRow as HTMLElement).querySelector('.catchup-badge');
    expect(badge).not.toBeInTheDocument();
    // Flag is authoritative — is_catchup:false wins even with catchup_days:5.
    expect((plainRow as HTMLElement).querySelector('.catchup-badge')).not.toBeInTheDocument();
  });
});

// GH #1022 / bead enhancedchannelmanager-0m06f.6.6: with "Mapped hidden" on, a
// group with zero visible streams is omitted, but only once its streams are
// known. A group that is not loaded (or only partly loaded) is not empty.
describe('StreamsPane hides groups emptied by "Mapped hidden" (GH #1022, bead enhancedchannelmanager-0m06f.6.6)', () => {
  const HIDE_STREAMS: Stream[] = [
    makeStream({ id: 1, name: 'CA Doc Mapped', channel_group_name: 'CA | Documentary' }),
    makeStream({ id: 3, name: 'UK Sports Mapped', channel_group_name: 'UK | Sports' }),
    makeStream({ id: 4, name: 'US News Unmapped', channel_group_name: 'US | News' }),
  ];
  const HIDE_GROUPS: StreamGroupInfo[] = [
    { name: 'CA | Documentary', count: 3 }, // partly loaded: 1 of 3
    { name: 'UK | Sports', count: 1 }, // fully loaded, all mapped
    { name: 'US | News', count: 1 }, // fully loaded, unmapped
    { name: 'Lazy Group', count: 5 }, // not loaded at all
  ];
  const MAPPED = new Set([1, 3]);

  function renderHidePane(overrides: Partial<React.ComponentProps<typeof StreamsPane>> = {}) {
    return renderPane({ streams: HIDE_STREAMS, streamGroups: HIDE_GROUPS, mappedStreamIds: MAPPED, ...overrides });
  }

  function groupHeaderNames() {
    return Array.from(document.querySelectorAll('.stream-group-header .group-name')).map((el) => el.textContent?.trim());
  }

  it('omits a fully loaded group whose every stream is mapped', async () => {
    const user = userEvent.setup();
    renderHidePane();
    await user.click(screen.getByRole('button', { name: /Hide mapped/ }));
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    expect(groupHeaderNames()).not.toContain('UK | Sports');
    expect(groupHeaderNames()).toContain('US | News');
  });

  it('keeps a group that is not loaded yet, or only partly loaded, rather than treating it as empty', async () => {
    const user = userEvent.setup();
    renderHidePane();
    await user.click(screen.getByRole('button', { name: /Hide mapped/ }));
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    expect(groupHeaderNames()).toContain('Lazy Group');
    expect(groupHeaderNames()).toContain('CA | Documentary');
  });

  it('restores the group, still expanded, when Mapped hidden is turned off', async () => {
    const user = userEvent.setup();
    renderHidePane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));
    await user.click(screen.getByRole('button', { name: /Hide mapped/ }));
    expect(groupHeaderNames()).not.toContain('UK | Sports');

    await user.click(screen.getByRole('button', { name: /Mapped hidden/ }));

    expect(groupHeaderNames()).toContain('UK | Sports');
    expect(screen.getByText('UK Sports Mapped')).toBeInTheDocument();
  });

  it('shows every group when Mapped hidden is off', async () => {
    const user = userEvent.setup();
    renderHidePane();
    await user.click(screen.getByRole('button', { name: /Expand all groups/i }));

    // "Lazy Group" has no prefix, so it sits in the trailing "Other" category.
    expect(groupHeaderNames()).toEqual(['CA | Documentary', 'UK | Sports', 'US | News', 'Lazy Group']);
  });

  it('combines with search: a group whose only matches are mapped is omitted', async () => {
    const user = userEvent.setup();
    renderHidePane({ searchTerm: 'Sports' });
    await user.click(screen.getByRole('button', { name: /Hide mapped/ }));

    expect(groupHeaderNames()).not.toContain('UK | Sports');
  });
});

// Policy decision of 2026-08-19: Dispatcharr's internal "custom" account is
// filtered from every list/select surface (bead enhancedchannelmanager-6qvts).
describe('StreamsPane provider filter hides the internal "custom" account (bead enhancedchannelmanager-6qvts)', () => {
  const PROVIDERS_WITH_CUSTOM = [
    { id: 1, name: 'custom', is_active: true },
    { id: 2, name: 'Real Provider', is_active: true },
    { id: 3, name: 'Second Provider', is_active: true },
  ] as unknown as M3UAccount[];

  it('omits it from the single-select provider options', async () => {
    const user = userEvent.setup();
    renderPane({ providers: PROVIDERS_WITH_CUSTOM });

    await user.click(screen.getByRole('button', { name: /All Providers/ }));

    const listbox = await screen.findByRole('listbox');
    const optionNames = within(listbox).getAllByRole('option').map((o) => o.textContent?.trim());
    expect(optionNames).toEqual(['All Providers', 'Real Provider', 'Second Provider']);
  });

  it('omits it from the multi-select checkbox list', async () => {
    const user = userEvent.setup();
    renderPane({ providers: PROVIDERS_WITH_CUSTOM, selectedProviders: [], onSelectedProvidersChange: vi.fn() });

    await user.click(screen.getByRole('button', { name: /All Providers/ }));

    expect(screen.getByRole('checkbox', { name: 'Real Provider' })).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'Second Provider' })).toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: 'custom' })).not.toBeInTheDocument();
  });

  it('does not include it in Select All', async () => {
    const user = userEvent.setup();
    const onSelectedProvidersChange = vi.fn();
    renderPane({ providers: PROVIDERS_WITH_CUSTOM, selectedProviders: [], onSelectedProvidersChange });

    await user.click(screen.getByRole('button', { name: /All Providers/ }));
    await user.click(screen.getByRole('button', { name: 'Select All' }));

    expect(onSelectedProvidersChange).toHaveBeenCalledWith([2, 3]);
  });
});

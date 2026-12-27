/**
 * TDD Tests for ChannelPipelineTab component.
 *
 * These tests define the expected behavior of the main channel pipeline tab BEFORE implementation.
 */
import type * as React from 'react';
import { describe, it, expect, beforeAll, afterAll, afterEach, vi } from 'vitest';
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import {
  server,
  mockDataStore,
  resetMockDataStore,
  createMockChannelPipelineRule,
  createMockChannelPipelineExecution,
} from '../../test/mocks/server';
import { ChannelPipelineTab } from './ChannelPipelineTab';
import { NotificationProvider } from '../../contexts/NotificationContext';
import { AuthProvider } from '../../hooks/useAuth';
import type { BulkUpdateRulesPatch } from '../../types/channelPipeline';

const renderWithProviders = (ui: React.JSX.Element) =>
  render(
    <AuthProvider>
      <NotificationProvider>{ui}</NotificationProvider>
    </AuthProvider>
  );

function expectDialogLabelledByVisibleHeading(dialog: HTMLElement, expectedName: string) {
  const titleId = dialog.getAttribute('aria-labelledby');
  expect(titleId).toBeTruthy();

  const title = document.getElementById(titleId!);
  expect(title).toBeVisible();
  expect(title).toHaveTextContent(expectedName);
  expect(title).toHaveAttribute('id', titleId);
}

/**
 * The rollback confirmation is open and its preview has answered (bead
 * hjtln.30): its Rollback button is aria-disabled until the operator has
 * been shown which later changes it would overwrite.
 */
function rollbackDialog() {
  return screen.getByRole('dialog', { name: 'Confirm Rollback' });
}

function rollbackConfirmButton() {
  return within(rollbackDialog()).getByRole('button', { name: 'Rollback' });
}

async function waitForRollbackConfirmReady() {
  await waitFor(() => {
    expect(screen.getByText(/confirm.*rollback/i)).toBeInTheDocument();
    expect(rollbackConfirmButton()).toHaveAttribute('aria-disabled', 'false');
  });
}

async function confirmRollback(user: ReturnType<typeof userEvent.setup>) {
  await user.click(rollbackConfirmButton());
}

// Setup MSW server
beforeAll(() => server.listen({ onUnhandledRequest: 'error' }));
afterEach(() => {
  // Bead bkhf7: a run still in flight when a test ends keeps polling every
  // second after the unmount. Once the file's jsdom window is torn down, its
  // next tick calls window.setTimeout and its catch raises a toast, so React's
  // setState throws "window is not defined" as an unhandled rejection that
  // fails an otherwise green coverage run. Runs once per test, before the
  // shared cleanup unmounts the tab (hooks run in stack order).
  const inFlight = screen.queryByText(/running\.\.\./i);
  vi.useRealTimers();
  server.resetHandlers();
  resetMockDataStore();
  if (inFlight) {
    cleanup(); // a throwing hook skips the shared cleanup; unmount here instead
    throw new Error('The test ended with a Channel Pipeline run still in flight; wait for the run to finish.');
  }
});
afterAll(() => server.close());

describe('ChannelPipelineTab', () => {
  describe('GH969 duplicate targeting', () => {
    it.each([
      { scope: true, pin: 42, manual: true, fold: true, providers: [1, 2] },
      { scope: false, pin: null, manual: false, fold: false, providers: [] },
      { scope: true, pin: null, manual: false, fold: false, providers: [] },
    ])('preserves targeting through Duplicate and reopen: %j', async ({ scope, pin, manual, fold, providers }) => {
      const user = userEvent.setup();
      const targeting = {
        match_scope_target_group: scope, match_scope_group_id: pin,
        allow_manual_channel_merge: manual, fold_match_key: fold,
        required_provider_ids: providers, m3u_account_id: 1, target_group_id: scope ? 43 : null,
      };
      const source = {
        ...createMockChannelPipelineRule({
          name: 'Targeted', priority: 0, match_count: 9,
          actions: [{ type: 'create_channel', name_template: '{stream_name}', group_id: 43 }],
        }),
        ...targeting, managed_channel_ids: [123],
      };
      const before = structuredClone(source);
      mockDataStore.channelPipelineRules.push(source);
      const requests: Record<string, unknown>[] = [];
      server.use(
        http.get('/api/channel-groups', () => HttpResponse.json([
          { id: 42, name: 'Pinned Sports' }, { id: 43, name: 'Action Sports' },
        ])),
        http.post('/api/channel-pipeline/rules', async ({ request }) => {
          const payload = await request.json() as Record<string, unknown>;
          requests.push(payload);
          const copy = { ...createMockChannelPipelineRule(), ...payload };
          mockDataStore.channelPipelineRules.push(copy);
          return HttpResponse.json(copy);
        }),
      );
      const view = renderWithProviders(<ChannelPipelineTab />);
      await screen.findByText('Targeted');
      await user.click(screen.getByRole('button', { name: 'Duplicate' }));
      await screen.findByText('Targeted (Copy)');
      expect(requests).toHaveLength(1);
      expect(requests[0]).toMatchObject({
        ...targeting, name: 'Targeted (Copy)', enabled: false,
        conditions: source.conditions, actions: source.actions,
      });
      for (const key of ['id', 'last_run_at', 'match_count', 'managed_channel_ids', 'created_at', 'updated_at']) {
        expect(requests[0]).not.toHaveProperty(key);
      }
      expect(source).toEqual(before);
      const copy = mockDataStore.channelPipelineRules.find(rule => rule.name === 'Targeted (Copy)')!;
      expect(copy.id).not.toBe(source.id);
      view.unmount();
      renderWithProviders(<ChannelPipelineTab />);
      const row = (await screen.findByText('Targeted (Copy)')).closest('[data-testid="rule-row"]')!;
      await user.click(within(row as HTMLElement).getByRole('button', { name: /^edit$/i }));
      await user.click(screen.getByRole('button', { name: /next/i }));
      expect(screen.getByRole('checkbox', { name: 'Scope merge lookups to a target group' })).toHaveProperty('checked', scope);
      expect(screen.getByRole('checkbox', { name: 'Allow merging into manual channels' })).toHaveProperty('checked', manual);
      expect(screen.getByRole('checkbox', { name: 'Ignore spacing and case differences when matching' })).toHaveProperty('checked', fold);
      if (scope) {
        expect(screen.getByRole('button', { name: pin === null ? /Auto.*use the Create Channel/ : /Pinned Sports/ })).toBeVisible();
      }
    });
  });

  describe('GH968 bulk channel sorting', () => {
    it.each(['clear', 'set', 'unchecked'] as const)(
      '%s goes through the bulk handler and survives reopening from GET',
      async (choice) => {
        const user = userEvent.setup();
        const rules = [
          createMockChannelPipelineRule({ name: 'Sort A', sort_field: 'stream_name' }),
          createMockChannelPipelineRule({ name: 'Sort B', sort_field: 'quality' }),
          createMockChannelPipelineRule({ name: 'Unselected', sort_field: 'provider_order' }),
        ];
        mockDataStore.channelPipelineRules.push(...rules);
        const requests: (BulkUpdateRulesPatch & { rule_ids: number[] })[] = [];
        server.use(http.post('/api/channel-pipeline/rules/bulk-update', async ({ request }) => {
          const payload = await request.json() as BulkUpdateRulesPatch & { rule_ids: number[] };
          requests.push(payload);
          const { rule_ids, ...patch } = payload;
          // HTTP boundary only: persistence is exercised by the real SQLite API tests.
          const updated = mockDataStore.channelPipelineRules
            .filter(rule => rule_ids.includes(rule.id))
            .map(rule => Object.assign(rule, patch));
          return HttpResponse.json({ rules: updated, updated_count: updated.length });
        }));

        const view = renderWithProviders(<ChannelPipelineTab />);
        await user.click(await screen.findByRole('checkbox', { name: 'Select Sort A' }));
        await user.click(screen.getByRole('checkbox', { name: 'Select Sort B' }));
        await user.click(screen.getByRole('button', { name: 'Bulk edit selected rules' }));
        const dialog = screen.getByRole('dialog', { name: /bulk edit rules/i });
        await user.click(within(dialog).getByRole('checkbox', { name: 'Apply channel sort' }));
        await user.click(within(dialog).getByRole('button', { name: /^Stream Name/ }));
        const label = choice === 'set' ? 'Group Name' : 'No sorting (keep manual numbers)';
        await user.click(screen.getByRole('option', { name: label }));
        if (choice === 'unchecked') {
          await user.click(within(dialog).getByRole('checkbox', { name: 'Apply channel sort' }));
          await user.click(within(dialog).getByRole('checkbox', { name: 'Apply orphan cleanup' }));
        }
        await user.click(within(dialog).getByRole('button', { name: /apply to selected/i }));
        await waitFor(() => expect(dialog).not.toBeInTheDocument());
        expect(requests).toEqual([{
          rule_ids: [rules[0].id, rules[1].id],
          ...(choice === 'unchecked'
            ? { orphan_action: 'delete' }
            : { sort_field: choice === 'set' ? 'group_name' : null, sort_order: 'asc', sort_regex: null }),
        }]);
        expect(screen.getByRole('checkbox', { name: 'Select Sort A' })).not.toBeChecked();
        expect(rules[2].sort_field).toBe('provider_order');

        // A fresh tab fetches rules instead of reusing hook state from the POST.
        view.unmount();
        renderWithProviders(<ChannelPipelineTab />);
        await user.click(await screen.findByRole('checkbox', { name: 'Select Sort A' }));
        await user.click(screen.getByRole('checkbox', { name: 'Select Sort B' }));
        await user.click(screen.getByRole('button', { name: 'Bulk edit selected rules' }));
        const reopened = screen.getByRole('dialog', { name: /bulk edit rules/i });
        await user.click(within(reopened).getByRole('checkbox', { name: 'Apply channel sort' }));
        expect(within(reopened).getByRole('button', {
          name: choice === 'unchecked' ? /^Stream Name/ : (name) => name.includes(label),
        })).toBeVisible();
        expect(rules[1].sort_field).toBe(choice === 'unchecked' ? 'quality' : choice === 'set' ? 'group_name' : null);
      },
    );
  });

  describe('rendering', () => {
    it('renders the channel pipeline tab container', () => {
      renderWithProviders(<ChannelPipelineTab />);

      expect(screen.getByTestId('channel-pipeline-tab')).toBeInTheDocument();
    });

    it('does not repeat the route title inside the tab body', () => {
      renderWithProviders(<ChannelPipelineTab />);

      expect(screen.queryByRole('heading', { name: 'Channel Pipeline' })).not.toBeInTheDocument();
    });

    it('renders rules section and execution section', () => {
      renderWithProviders(<ChannelPipelineTab />);

      expect(screen.getByRole('heading', { name: /^rules$/i })).toBeInTheDocument();
      expect(screen.getByRole('heading', { name: /execution/i })).toBeInTheDocument();
    });

    it('renders action buttons', () => {
      renderWithProviders(<ChannelPipelineTab />);

      expect(screen.getByRole('button', { name: /create rule/i })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /^run$/i })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /^dry run$/i })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Dry Run as M3U Refresh' })).toBeInTheDocument();
    });

    // enhancedchannelmanager-dpwds: a toolbar control that previews the run as
    // the unattended M3U refresh (preview_trigger=m3u_refresh), so the
    // pending-merge deferral prediction is reachable from the UI.
    describe('Dry Run as M3U Refresh (dpwds)', () => {
      type RunBody = { dry_run?: boolean; rule_ids?: number[]; preview_trigger?: string };
      const captureRuns = () => {
        const bodies: RunBody[] = [];
        server.use(
          http.post('/api/channel-pipeline/run', async ({ request }) => {
            const body = await request.json() as RunBody;
            bodies.push(body);
            const execution = createMockChannelPipelineExecution({
              mode: 'dry_run', triggered_by: 'm3u_refresh', status: 'completed',
              warnings: [{
                type: 'pending_merge_deferral_predicted', predicted: true,
                stream_count: 3, action_count: 3, pending_merge_ids: [7],
                new_row_count: 0, message: 'PREDICTED: 3 streams would be deferred',
              }] as never,
            });
            mockDataStore.channelPipelineExecutions.unshift(execution);
            return HttpResponse.json(
              { execution_id: execution.id, status: 'running', message: 'started' },
              { status: 202 },
            );
          }),
        );
        return bodies;
      };

      it('has its own clearly named button that explains the difference', async () => {
        mockDataStore.channelPipelineRules.push(
          createMockChannelPipelineRule({ name: 'Active Rule', enabled: true }),
        );
        renderWithProviders(<ChannelPipelineTab />);
        const button = await screen.findByRole('button', { name: 'Dry Run as M3U Refresh' });
        // Existing buttons are unchanged and distinct.
        expect(screen.getByRole('button', { name: /^dry run$/i })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: /^run$/i })).toBeInTheDocument();
        // Help text is exposed to assistive tech (aria-describedby) and on hover (title).
        const describedBy = button.getAttribute('aria-describedby');
        expect(describedBy).toBeTruthy();
        const help = document.getElementById(describedBy!);
        expect(help).toHaveTextContent(/run on refresh/i);
        expect(help).toHaveTextContent(/pending merge/i);
        expect(help).toHaveTextContent(/never changes anything/i);
        expect(button).toHaveAttribute('title', help!.textContent!);
      });

      it('posts dry_run with preview_trigger=m3u_refresh and no rule_ids', async () => {
        const user = userEvent.setup();
        const bodies = captureRuns();
        mockDataStore.channelPipelineRules.push(
          createMockChannelPipelineRule({ name: 'Active Rule', enabled: true }),
        );
        renderWithProviders(<ChannelPipelineTab />);
        await user.click(await screen.findByRole('button', { name: 'Dry Run as M3U Refresh' }));
        await waitFor(() => expect(bodies).toHaveLength(1));
        expect(bodies[0]).toEqual({ dry_run: true, preview_trigger: 'm3u_refresh' });
        // Worded as a prediction, naming the predicted deferral.
        expect(await screen.findByText(/dry run as m3u refresh complete/i)).toBeInTheDocument();
        expect(screen.getByText(/3 streams.*deferred by pending merges/i)).toBeInTheDocument();
      });

      it('leaves the existing Dry Run and Run requests without preview_trigger', async () => {
        const user = userEvent.setup();
        const bodies = captureRuns();
        mockDataStore.channelPipelineRules.push(
          createMockChannelPipelineRule({ name: 'Active Rule', enabled: true }),
        );
        renderWithProviders(<ChannelPipelineTab />);
        await user.click(await screen.findByRole('button', { name: /^dry run$/i }));
        await waitFor(() => expect(bodies).toHaveLength(1));
        expect(bodies[0]).toEqual({ dry_run: true });
        expect(bodies[0]).not.toHaveProperty('preview_trigger');
      });

      it('is disabled when no rule is enabled, like the other run buttons', async () => {
        mockDataStore.channelPipelineRules.push(createMockChannelPipelineRule({ enabled: false }));
        renderWithProviders(<ChannelPipelineTab />);
        await waitFor(() => {
          expect(screen.getByRole('button', { name: 'Dry Run as M3U Refresh' })).toBeDisabled();
        });
      });

      it('shows the server reason when the refresh is suppressed', async () => {
        const user = userEvent.setup();
        server.use(
          http.post('/api/channel-pipeline/run', () => HttpResponse.json(
            { detail: { code: 'refresh_suppressed', message: 'Rules do not run after an M3U refresh right now: the circuit breaker is tripped.' } },
            { status: 409 },
          )),
        );
        mockDataStore.channelPipelineRules.push(
          createMockChannelPipelineRule({ name: 'Active Rule', enabled: true }),
        );
        renderWithProviders(<ChannelPipelineTab />);
        await user.click(await screen.findByRole('button', { name: 'Dry Run as M3U Refresh' }));
        expect(await screen.findByText(/circuit breaker is tripped/i)).toBeInTheDocument();
      });

      it('shows the server explanation when no rule would run on a refresh', async () => {
        const user = userEvent.setup();
        server.use(
          http.post('/api/channel-pipeline/run', () => HttpResponse.json(
            { detail: { code: 'no_refresh_rules', message: 'No enabled rule would run on an M3U refresh.' } },
            { status: 409 },
          )),
        );
        mockDataStore.channelPipelineRules.push(
          createMockChannelPipelineRule({ name: 'Active Rule', enabled: true }),
        );
        renderWithProviders(<ChannelPipelineTab />);
        await user.click(await screen.findByRole('button', { name: 'Dry Run as M3U Refresh' }));
        expect(await screen.findByText(/no enabled rule would run on an m3u refresh/i)).toBeInTheDocument();
      });
    });

    it('labels the header debug bundle action "Pipeline Debug Bundle" to disambiguate from the whole-app bundle in Settings (bead 09x38.15 item 4)', () => {
      renderWithProviders(<ChannelPipelineTab />);

      expect(screen.getByRole('button', { name: /pipeline debug bundle/i })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /^debug bundle$/i })).not.toBeInTheDocument();
    });
  });

  describe('rules list', () => {
    it('displays list of rules', async () => {
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'Rule 1' }),
        createMockChannelPipelineRule({ name: 'Rule 2' }),
        createMockChannelPipelineRule({ name: 'Rule 3' })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText('Rule 1')).toBeInTheDocument();
        expect(screen.getByText('Rule 2')).toBeInTheDocument();
        expect(screen.getByText('Rule 3')).toBeInTheDocument();
      });
    });

    it('shows empty state when no rules exist', async () => {
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText(/no rules/i)).toBeInTheDocument();
      });
    });

    it('Event Sync badge tooltip reflects auto_run state (bead xeli0)', async () => {
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({
          name: 'AutoRun ES',
          event_sync_config: {
            master_group_id: 1, secondary_group_ids: [2], auto_run: true,
          },
        }),
        createMockChannelPipelineRule({
          name: 'Manual ES',
          event_sync_config: {
            master_group_id: 1, secondary_group_ids: [2], auto_run: false,
          },
        })
      );

      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => expect(screen.getByText('AutoRun ES')).toBeInTheDocument());

      const autoRow = screen.getByText('AutoRun ES').closest('tr');
      const manualRow = screen.getByText('Manual ES').closest('tr');
      expect(
        within(autoRow!).getByText('Event Sync').getAttribute('title')
      ).toContain('automatically after each M3U refresh');
      expect(
        within(manualRow!).getByText('Event Sync').getAttribute('title')
      ).toContain('never on unattended refresh');
    });

    it('shows rule enabled/disabled status', async () => {
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'Enabled Rule', enabled: true }),
        createMockChannelPipelineRule({ name: 'Disabled Rule', enabled: false })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        const enabledRow = screen.getByText('Enabled Rule').closest('tr');
        const disabledRow = screen.getByText('Disabled Rule').closest('tr');

        // Look for status badges specifically
        const enabledBadge = within(enabledRow!).getByText('Enabled');
        const disabledBadge = within(disabledRow!).getByText('Disabled');

        expect(enabledBadge).toHaveClass('badge', 'badge-sm', 'badge-uppercase', 'badge-success');
        expect(disabledBadge).toHaveClass('badge', 'badge-sm', 'badge-uppercase');
      });
    });

    it('shows enabled standard and Event Sync rules outside their inclusive UTC active window as inactive', async () => {
      const today = new Date().toISOString().slice(0, 10);
      const offsetUtcDate = (days: number) => {
        const date = new Date(`${today}T00:00:00Z`);
        date.setUTCDate(date.getUTCDate() + days);
        return date.toISOString().slice(0, 10);
      };
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({
          name: 'Future Standard Rule',
          enabled: true,
          active_from: offsetUtcDate(1),
        }),
        createMockChannelPipelineRule({
          name: 'Expired Event Sync Rule',
          enabled: true,
          active_until: offsetUtcDate(-1),
          event_sync_config: {
            master_group_id: 1, secondary_group_ids: [2], auto_run: false,
          },
        }),
        createMockChannelPipelineRule({
          name: 'Boundary Rule',
          enabled: true,
          active_from: today,
          active_until: today,
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);

      const futureRow = (await screen.findByText('Future Standard Rule')).closest('tr')!;
      const expiredEventSyncRow = screen.getByText('Expired Event Sync Rule').closest('tr')!;
      const boundaryRow = screen.getByText('Boundary Rule').closest('tr')!;
      const inactiveLabel = 'Inactive: enabled, but outside its active date window in UTC';

      expect(within(futureRow).getByRole('cell', { name: inactiveLabel })).toBeInTheDocument();
      expect(within(expiredEventSyncRow).getByRole('cell', { name: inactiveLabel })).toBeInTheDocument();
      expect(within(boundaryRow).getByRole('cell', { name: 'Enabled' }))
        .toContainElement(within(boundaryRow).getByText('Enabled'));
    });

    it('updates active-window statuses and selected-rule eligibility across UTC midnight without remounting', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      // One second before UTC midnight: the reschedule floor is one second.
      vi.setSystemTime(new Date('2026-09-02T23:59:59.000Z'));
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({
          name: 'Expires Tonight', enabled: true, active_until: '2026-09-02',
        }),
        createMockChannelPipelineRule({
          name: 'Starts Tomorrow', enabled: true, active_from: '2026-09-03',
        }),
      );

      const view = renderWithProviders(<ChannelPipelineTab />);
      const expiringRow = (await screen.findByText('Expires Tonight')).closest('tr')!;
      const startingRow = screen.getByText('Starts Tomorrow').closest('tr')!;
      expect(within(expiringRow).getByRole('cell', { name: 'Enabled' })).toBeInTheDocument();
      expect(within(startingRow).getByRole('cell', {
        name: 'Inactive: enabled, but outside its active date window in UTC',
      })).toBeInTheDocument();

      await user.click(within(expiringRow).getByRole('checkbox', { name: 'Select Expires Tonight' }));
      await user.click(screen.getByRole('button', { name: /run selected rules/i }));
      const dialog = await screen.findByRole('dialog', { name: /run 1 selected rule/i });
      expect(within(dialog).getByRole('button', { name: /^run selected$/i })).toBeEnabled();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });

      expect(view.container).toContainElement(expiringRow);
      expect(within(expiringRow).getByRole('cell', {
        name: 'Inactive: enabled, but outside its active date window in UTC',
      })).toBeInTheDocument();
      expect(within(startingRow).getByRole('cell', { name: 'Enabled' })).toBeInTheDocument();
      expect(within(dialog).getByText(/outside its active date window/i)).toBeInTheDocument();
      expect(within(dialog).getByRole('button', { name: /^run selected$/i })).toBeDisabled();
    });

    // oo2mx: active dates are days in the Settings timezone, not UTC days.
    describe('operator timezone (oo2mx)', () => {
      const seedTonightAndTomorrow = (tonight: string, tomorrow: string) => {
        mockDataStore.channelPipelineRules.push(
          createMockChannelPipelineRule({
            name: 'Expires Tonight', enabled: true, active_until: tonight,
          }),
          createMockChannelPipelineRule({
            name: 'Starts Tomorrow', enabled: true, active_from: tomorrow,
          }),
        );
      };
      const statusCell = (row: HTMLElement, name: string) => within(row).getByRole('cell', { name });

      it.each([
        // 23:59:59 on 14 March in US Central; UTC is already the 15th.
        ['America/Chicago', 'US: Central Time (CT)', '2026-03-15T04:59:59.000Z'],
        // 23:59:59 on 14 March in Tokyo; UTC is still the 14th at 14:59.
        ['Asia/Tokyo', 'Asia: Tokyo (JST)', '2026-03-14T14:59:59.000Z'],
      ])('decides the badge on %s days and rolls over at its midnight', async (zone, label, instant) => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        vi.setSystemTime(new Date(instant));
        seedTonightAndTomorrow('2026-03-14', '2026-03-15');
        const inactive = `Inactive: enabled, but outside its active date window in ${label}`;

        renderWithProviders(<ChannelPipelineTab userTimezone={zone} />);
        const expiringRow = (await screen.findByText('Expires Tonight')).closest('tr')!;
        const startingRow = screen.getByText('Starts Tomorrow').closest('tr')!;
        expect(statusCell(expiringRow, 'Enabled')).toBeInTheDocument();
        expect(statusCell(startingRow, inactive)).toBeInTheDocument();

        await act(async () => {
          await vi.advanceTimersByTimeAsync(1000);
        });

        expect(statusCell(expiringRow, inactive)).toBeInTheDocument();
        expect(statusCell(startingRow, 'Enabled')).toBeInTheDocument();
      });

      it('does not roll over at UTC midnight west of UTC', async () => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        // 18:59:59 on 15 March in US Central, one second before UTC midnight.
        vi.setSystemTime(new Date('2026-03-15T23:59:59.000Z'));
        seedTonightAndTomorrow('2026-03-15', '2026-03-16');
        const inactive = 'Inactive: enabled, but outside its active date window in US: Central Time (CT)';

        renderWithProviders(<ChannelPipelineTab userTimezone="America/Chicago" />);
        const expiringRow = (await screen.findByText('Expires Tonight')).closest('tr')!;
        const startingRow = screen.getByText('Starts Tomorrow').closest('tr')!;
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2000);
        });

        expect(statusCell(expiringRow, 'Enabled')).toBeInTheDocument();
        expect(statusCell(startingRow, inactive)).toBeInTheDocument();
      });

      it('reads an invalid timezone as UTC', async () => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        // 23:30 on 14 March in US Central, but the UTC date is the 15th.
        vi.setSystemTime(new Date('2026-03-15T04:30:00Z'));
        seedTonightAndTomorrow('2026-03-14', '2026-03-15');

        renderWithProviders(<ChannelPipelineTab userTimezone="Not/AZone" />);
        const expiringRow = (await screen.findByText('Expires Tonight')).closest('tr')!;
        const startingRow = screen.getByText('Starts Tomorrow').closest('tr')!;
        expect(statusCell(expiringRow, 'Inactive: enabled, but outside its active date window in UTC'))
          .toBeInTheDocument();
        expect(statusCell(startingRow, 'Enabled')).toBeInTheDocument();
      });

      it('names a zone missing from the Settings list by its IANA name', async () => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        vi.setSystemTime(new Date('2026-03-15T04:30:00Z')); // 01:30 on the 15th in Santiago
        seedTonightAndTomorrow('2026-03-14', '2026-03-16');

        renderWithProviders(<ChannelPipelineTab userTimezone="America/Santiago" />);
        const expiringRow = (await screen.findByText('Expires Tonight')).closest('tr')!;
        expect(statusCell(expiringRow, 'Inactive: enabled, but outside its active date window in America/Santiago'))
          .toBeInTheDocument();
      });

      // Review W2: a Settings save hands the tab a new zone without a remount.
      it('re-decides the badge at once when the timezone prop changes', async () => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        vi.setSystemTime(new Date('2026-03-15T04:30:00Z')); // UTC 15th; US Central 14th
        seedTonightAndTomorrow('2026-03-14', '2026-03-15');

        const view = renderWithProviders(<ChannelPipelineTab />);
        const expiringRow = (await screen.findByText('Expires Tonight')).closest('tr')!;
        const startingRow = screen.getByText('Starts Tomorrow').closest('tr')!;
        expect(statusCell(expiringRow, 'Inactive: enabled, but outside its active date window in UTC'))
          .toBeInTheDocument();

        view.rerender(
          <AuthProvider>
            <NotificationProvider><ChannelPipelineTab userTimezone="America/Chicago" /></NotificationProvider>
          </AuthProvider>,
        );

        await waitFor(() => expect(statusCell(expiringRow, 'Enabled')).toBeInTheDocument());
        expect(statusCell(startingRow, 'Inactive: enabled, but outside its active date window in US: Central Time (CT)'))
          .toBeInTheDocument();
      });

      // Review N3: a sleeping laptop freezes timers; showing the tab again
      // must re-read the day rather than wait for a midnight timer.
      it('re-reads the day when the page becomes visible again', async () => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        vi.setSystemTime(new Date('2026-03-14T20:00:00Z')); // 15:00 on the 14th in US Central
        seedTonightAndTomorrow('2026-03-14', '2026-03-15');

        renderWithProviders(<ChannelPipelineTab userTimezone="America/Chicago" />);
        const expiringRow = (await screen.findByText('Expires Tonight')).closest('tr')!;
        expect(statusCell(expiringRow, 'Enabled')).toBeInTheDocument();

        // The machine slept through midnight: the wall clock jumped, but no
        // timer fired.
        vi.setSystemTime(new Date('2026-03-15T14:00:00Z')); // 09:00 on the 15th
        const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
        act(() => {
          document.dispatchEvent(new Event('visibilitychange'));
        });

        expect(statusCell(expiringRow, 'Inactive: enabled, but outside its active date window in US: Central Time (CT)'))
          .toBeInTheDocument();
        visibility.mockRestore();
      });

      it('uses the zone for Run Selected eligibility', async () => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        vi.setSystemTime(new Date('2026-03-15T04:30:00Z')); // 23:30 on the 14th in US Central
        const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
        seedTonightAndTomorrow('2026-03-14', '2026-03-15');

        renderWithProviders(<ChannelPipelineTab userTimezone="America/Chicago" />);
        const expiringRow = (await screen.findByText('Expires Tonight')).closest('tr')!;
        await user.click(within(expiringRow).getByRole('checkbox', { name: 'Select Expires Tonight' }));
        await user.click(screen.getByRole('button', { name: /run selected rules/i }));
        const dialog = await screen.findByRole('dialog', { name: /run 1 selected rule/i });
        expect(within(dialog).queryByText(/outside its active date window/i)).not.toBeInTheDocument();
        expect(within(dialog).getByRole('button', { name: /^run selected$/i })).toBeEnabled();
      });

      it.each([
        [/standard rule/i],
        [/event sync rule/i],
      ])('names the zone in the rule editor opened from Create Rule (%s)', async (kind) => {
        const user = userEvent.setup();
        renderWithProviders(<ChannelPipelineTab userTimezone="America/Chicago" />);

        await user.click(screen.getByRole('button', { name: /create rule/i }));
        await user.click(await screen.findByRole('button', { name: kind }));

        expect(await screen.findByText('Active date window (optional), in US: Central Time (CT)'))
          .toBeInTheDocument();
      });
    });

    it('keeps disabled status and selected-rule reason ahead of out-of-window status', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({
          name: 'Disabled Future Rule',
          enabled: false,
          active_from: '2099-01-01',
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      const row = (await screen.findByText('Disabled Future Rule')).closest('tr')!;
      expect(within(row).getByRole('cell', { name: 'Disabled' })).toBeInTheDocument();
      expect(within(row).queryByRole('cell', { name: /inactive/i })).not.toBeInTheDocument();

      await user.click(within(row).getByRole('checkbox', { name: 'Select Disabled Future Rule' }));
      await user.click(screen.getByRole('button', { name: /run selected rules/i }));
      const dialog = await screen.findByRole('dialog', { name: /run 1 selected rule/i });
      expect(within(dialog).getByText('Disabled rules cannot run.')).toBeInTheDocument();
      expect(within(dialog).queryByText(/outside its active date window/i)).not.toBeInTheDocument();
      expect(within(dialog).getByRole('button', { name: /^run selected$/i })).toBeDisabled();
    });

    it('shows rule priority', async () => {
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'High Priority', priority: 1 }),
        createMockChannelPipelineRule({ name: 'Low Priority', priority: 100 })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        const highRow = screen.getByText('High Priority').closest('tr');
        expect(within(highRow!).getByText('1')).toBeInTheDocument();
      });
    });

    it('shows rule match count', async () => {
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'Popular Rule', match_count: 150 })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        // Match count appears in multiple places; just verify at least one exists
        const matches = screen.getAllByText('150');
        expect(matches.length).toBeGreaterThan(0);
      });
    });

    it('sorts rules by priority by default', async () => {
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'Third', priority: 30 }),
        createMockChannelPipelineRule({ name: 'First', priority: 10 }),
        createMockChannelPipelineRule({ name: 'Second', priority: 20 })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        const rows = screen.getAllByRole('row').slice(1); // Skip header row
        expect(within(rows[0]).getByText('First')).toBeInTheDocument();
        expect(within(rows[1]).getByText('Second')).toBeInTheDocument();
        expect(within(rows[2]).getByText('Third')).toBeInTheDocument();
      });
    });
  });

  describe('rule actions', () => {
    it('allows toggling rule enabled state', async () => {
      const user = userEvent.setup();
      const rule = createMockChannelPipelineRule({ name: 'Test Rule', enabled: true });
      mockDataStore.channelPipelineRules.push(rule);

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText('Test Rule')).toBeInTheDocument();
      });

      const toggleButton = screen.getByRole('button', { name: /toggle.*enabled/i });
      await user.click(toggleButton);

      await waitFor(() => {
        expect(screen.getByText(/disabled/i)).toBeInTheDocument();
      });
    });

    it('allows editing a rule', async () => {
      const user = userEvent.setup();
      const rule = createMockChannelPipelineRule({ name: 'Editable Rule' });
      mockDataStore.channelPipelineRules.push(rule);

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText('Editable Rule')).toBeInTheDocument();
      });

      // Click the edit button (exact match to avoid toggle button)
      await user.click(screen.getByRole('button', { name: 'Edit' }));

      // Should open rule builder modal
      await waitFor(() => {
        expect(screen.getByRole('dialog')).toBeInTheDocument();
        expect(screen.getByLabelText(/rule name/i)).toHaveValue('Editable Rule');
      });
    });

    it('allows deleting a rule', async () => {
      const user = userEvent.setup();
      const rule = createMockChannelPipelineRule({ name: 'Deletable Rule' });
      mockDataStore.channelPipelineRules.push(rule);

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText('Deletable Rule')).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /delete/i }));

      const deleteDialog = await screen.findByRole('dialog', { name: 'Confirm Delete' });
      expectDialogLabelledByVisibleHeading(deleteDialog, 'Confirm Delete');

      await user.click(within(deleteDialog).getByRole('button', { name: /confirm/i }));

      await waitFor(() => {
        expect(screen.queryByText('Deletable Rule')).not.toBeInTheDocument();
      });
    });

    it('allows duplicating a rule', async () => {
      const user = userEvent.setup();
      const rule = createMockChannelPipelineRule({ name: 'Original Rule' });
      mockDataStore.channelPipelineRules.push(rule);

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText('Original Rule')).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /duplicate/i }));

      await waitFor(() => {
        expect(screen.getByText(/Original Rule.*Copy/)).toBeInTheDocument();
      });
    });
  });

  describe('create rule', () => {
    it('opens the rule-kind chooser, then the rule builder for a standard rule', async () => {
      const user = userEvent.setup();
      renderWithProviders(<ChannelPipelineTab />);

      await user.click(screen.getByRole('button', { name: /create rule/i }));

      // Kind chooser first (epic ti939): standard vs event sync
      await waitFor(() => {
        expect(screen.getByRole('dialog')).toBeInTheDocument();
        expect(screen.getByTestId('rule-kind-chooser')).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /standard rule/i }));

      await waitFor(() => {
        expect(screen.getByLabelText(/rule name/i)).toHaveValue('');
      });
    });

    it('opens the event sync editor when the Event Sync kind is chosen', async () => {
      const user = userEvent.setup();
      renderWithProviders(<ChannelPipelineTab />);

      await user.click(screen.getByRole('button', { name: /create rule/i }));
      await user.click(await screen.findByRole('button', { name: /event sync rule/i }));

      await waitFor(() => {
        expect(screen.getByTestId('event-sync-editor')).toBeInTheDocument();
      });
      // Phase 1A hard constraint: no apply/attach control anywhere
      expect(screen.queryByRole('button', { name: /apply|attach/i })).toBeNull();
    });

    it('adds new rule to list after creation', async () => {
      const user = userEvent.setup();
      renderWithProviders(<ChannelPipelineTab />);

      await user.click(screen.getByRole('button', { name: /create rule/i }));
      await user.click(await screen.findByRole('button', { name: /standard rule/i }));

      // Fill in the form
      await user.type(screen.getByLabelText(/rule name/i), 'Brand New Rule');

      // Add condition (defaults to Stream Name Contains) and fill value
      await user.click(screen.getByRole('button', { name: /add condition/i }));
      await user.type(screen.getByPlaceholderText(/enter text/i), 'test');

      // Add action (adds blank action) and select Skip type
      await user.click(screen.getByRole('button', { name: /add action/i }));
      await user.click(screen.getByRole('combobox', { name: /action type/i }));
      await user.click(screen.getByRole('option', { name: /skip/i }));

      // Save
      await user.click(screen.getByRole('button', { name: /save/i }));

      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
        expect(screen.getByText('Brand New Rule')).toBeInTheDocument();
      });
    });
  });

  describe('run pipeline', () => {
    it('runs pipeline in execute mode', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'Active Rule', enabled: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText('Active Rule')).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /^run$/i }));

      await waitFor(() => {
        // Should show execution result banner with "Created X channels"
        expect(screen.getByText(/execution complete/i)).toBeInTheDocument();
        expect(screen.getByText(/created.*channels/i)).toBeInTheDocument();
      });
    });

    it('runs pipeline in dry-run mode', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'Active Rule', enabled: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText('Active Rule')).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /^dry run$/i }));

      await waitFor(() => {
        expect(screen.getByText(/dry.*run complete/i)).toBeInTheDocument();
        expect(screen.getByText(/would create/i)).toBeInTheDocument();
      });
    });

    it('shows loading state during execution', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ enabled: true })
      );

      // Hold the run request until the loading state has been observed, then
      // let the run reach a terminal status the poller can find (bead bkhf7:
      // execution 1 was never stored, so the poller retried a 404 every second
      // long after the test ended).
      let releaseRun!: () => void;
      const runHeld = new Promise<void>(resolve => { releaseRun = resolve; });
      server.use(
        http.post('/api/channel-pipeline/run', async () => {
          await runHeld;
          const execution = createMockChannelPipelineExecution({
            mode: 'execute', status: 'completed', channels_created: 3,
          });
          mockDataStore.channelPipelineExecutions.unshift(execution);
          return HttpResponse.json(
            { execution_id: execution.id, status: 'running', message: 'started' },
            { status: 202 }
          );
        })
      );
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^run$/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /^run$/i }));

      // Should show loading indicator while running
      // The button text changes to "Running..." with a spinning icon
      await waitFor(() => {
        expect(screen.getByText(/running\.\.\./i)).toBeInTheDocument();
      });

      // Let the run finish before the test ends.
      releaseRun();
      expect(await screen.findByText(/execution complete - created 3 channels/i)).toBeInTheDocument();
      await waitFor(() => expect(screen.queryByText(/running\.\.\./i)).not.toBeInTheDocument());
    });

    it('disables run buttons when no enabled rules exist', async () => {
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ enabled: false })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^run$/i })).toBeDisabled();
        expect(screen.getByRole('button', { name: /^dry run$/i })).toBeDisabled();
      });
    });

    it('confirms and runs exactly the selected rules in displayed order, then clears selection', async () => {
      const user = userEvent.setup();
      const bodies: Array<{ dry_run?: boolean; rule_ids?: number[] }> = [];
      const later = createMockChannelPipelineRule({ name: 'Later', priority: 20, enabled: true });
      const first = createMockChannelPipelineRule({ name: 'First', priority: 10, enabled: true });
      const unselected = createMockChannelPipelineRule({ name: 'Unselected', priority: 30, enabled: true });
      mockDataStore.channelPipelineRules.push(later, first, unselected);
      server.use(
        http.post('/api/channel-pipeline/run-selected', async ({ request }) => {
          const body = await request.json() as { dry_run?: boolean; rule_ids?: number[] };
          bodies.push(body);
          const execution = createMockChannelPipelineExecution({
            status: 'completed',
            selected_rule_ids: body.rule_ids,
            run_scope: 'selected',
          });
          mockDataStore.channelPipelineExecutions.unshift(execution);
          return HttpResponse.json(
            { execution_id: execution.id, status: 'running', message: 'started' },
            { status: 202 },
          );
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await screen.findByText('First');
      await user.click(screen.getByRole('checkbox', { name: 'Select Later' }));
      await user.click(screen.getByRole('checkbox', { name: 'Select First' }));
      await user.click(screen.getByRole('button', { name: /run selected rules/i }));

      const dialog = await screen.findByRole('dialog', { name: /run 2 selected rules/i });
      expect(within(dialog).getByText('First')).toBeInTheDocument();
      expect(within(dialog).getByText('Later')).toBeInTheDocument();
      expect(within(dialog).queryByText('Unselected')).not.toBeInTheDocument();
      await user.click(within(dialog).getByRole('button', { name: /^run selected$/i }));

      await waitFor(() => expect(bodies).toEqual([
        { dry_run: false, rule_ids: [first.id, later.id] },
      ]));
      await waitFor(() => {
        expect(screen.getByRole('checkbox', { name: 'Select First' })).not.toBeChecked();
        expect(screen.getByRole('checkbox', { name: 'Select Later' })).not.toBeChecked();
      });
    });

    it('rejects partial eligibility in confirmation without sending a request', async () => {
      const user = userEvent.setup();
      let requestCount = 0;
      const runnable = createMockChannelPipelineRule({ name: 'Runnable', priority: 1, enabled: true });
      const disabled = createMockChannelPipelineRule({ name: 'Disabled', priority: 2, enabled: false });
      mockDataStore.channelPipelineRules.push(runnable, disabled);
      server.use(
        http.post('/api/channel-pipeline/run-selected', () => {
          requestCount += 1;
          return HttpResponse.json({}, { status: 500 });
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await screen.findByText('Runnable');
      await user.click(screen.getByRole('checkbox', { name: 'Select Runnable' }));
      await user.click(screen.getByRole('checkbox', { name: 'Select Disabled' }));
      await user.click(screen.getByRole('button', { name: /run selected rules/i }));

      const dialog = await screen.findByRole('dialog', { name: /run 2 selected rules/i });
      expect(within(dialog).getByText(/disabled rules cannot run/i)).toBeInTheDocument();
      expect(within(dialog).getByRole('button', { name: /^run selected$/i })).toBeDisabled();
      await user.click(within(dialog).getByRole('button', { name: /cancel/i }));
      expect(requestCount).toBe(0);
      expect(screen.getByRole('checkbox', { name: 'Select Runnable' })).toBeChecked();
      expect(screen.getByRole('checkbox', { name: 'Select Disabled' })).toBeChecked();
    });

    it('identifies an out-of-window selection as ineligible', async () => {
      const user = userEvent.setup();
      const inactive = createMockChannelPipelineRule({
        name: 'Future Rule', enabled: true, active_from: '2099-01-01',
      });
      mockDataStore.channelPipelineRules.push(inactive);

      renderWithProviders(<ChannelPipelineTab />);
      await screen.findByText('Future Rule');
      await user.click(screen.getByRole('checkbox', { name: 'Select Future Rule' }));
      await user.click(screen.getByRole('button', { name: /run selected rules/i }));

      const dialog = await screen.findByRole('dialog', { name: /run 1 selected rule/i });
      expect(within(dialog).getByText(/outside its active date window/i)).toBeInTheDocument();
      expect(within(dialog).getByRole('button', { name: /^run selected$/i })).toBeDisabled();
    });

    it('blocks a selected rule that disappears during a rules refresh', async () => {
      const user = userEvent.setup();
      const vanishing = createMockChannelPipelineRule({
        name: 'Vanishing Rule', enabled: true,
      });
      mockDataStore.channelPipelineRules.push(vanishing);

      renderWithProviders(<ChannelPipelineTab />);
      await screen.findByText('Vanishing Rule');
      await user.click(screen.getByRole('checkbox', { name: 'Select Vanishing Rule' }));

      mockDataStore.channelPipelineRules.length = 0;
      await user.click(screen.getByRole('button', { name: /^run$/i }));
      await waitFor(() => {
        expect(screen.queryByText('Vanishing Rule')).not.toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /run selected rules/i }));
      const dialog = await screen.findByRole('dialog', { name: /run 1 selected rule/i });
      expect(within(dialog).getByText(/rule no longer exists/i)).toBeInTheDocument();
      expect(within(dialog).getByRole('button', { name: /^run selected$/i })).toBeDisabled();
    });
  });

  describe('event_sync per-rule run (utswf)', () => {
    // Capture the bodies POSTed to the run endpoint so we can assert on
    // dry_run / rule_ids without depending on the poll internals.
    const installRunCapture = (): Array<{ dry_run?: boolean; rule_ids?: number[] }> => {
      const bodies: Array<{ dry_run?: boolean; rule_ids?: number[] }> = [];
      server.use(
        http.post('/api/channel-pipeline/run', async ({ request }) => {
          const body = (await request.json()) as { dry_run?: boolean; rule_ids?: number[] };
          bodies.push(body);
          const execution = createMockChannelPipelineExecution({
            mode: body.dry_run ? 'dry_run' : 'execute',
            status: 'completed',
            channels_created: 0,
            streams_matched: 2,
          });
          mockDataStore.channelPipelineExecutions.unshift(execution);
          return HttpResponse.json(
            { execution_id: execution.id, status: 'running', message: 'started' },
            { status: 202 }
          );
        })
      );
      return bodies;
    };

    const pushEventSyncRule = (
      name: string,
      extraConfig: Record<string, unknown> = {}
    ) => {
      const rule = createMockChannelPipelineRule({
        name,
        enabled: true,
        event_sync_config: {
          master_group_id: 1, secondary_group_ids: [2], auto_run: false,
          ...extraConfig,
        },
      });
      mockDataStore.channelPipelineRules.push(rule);
      return rule;
    };

    it('renders per-rule Run and Test affordances on an event_sync row', async () => {
      const rule = pushEventSyncRule('ES Rule');
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => expect(screen.getByText('ES Rule')).toBeInTheDocument());
      const row = screen.getByText('ES Rule').closest('tr')!;

      expect(within(row).getByRole('button', { name: `Run ${rule.name}` })).toBeInTheDocument();
      expect(within(row).getByRole('button', { name: `Test ${rule.name}` })).toBeInTheDocument();
    });

    it('Test (dry run) on an event_sync row runs immediately with dry_run=true and no confirm', async () => {
      const user = userEvent.setup();
      const bodies = installRunCapture();
      const rule = pushEventSyncRule('ES Rule');
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => expect(screen.getByText('ES Rule')).toBeInTheDocument());
      const row = screen.getByText('ES Rule').closest('tr')!;

      await user.click(within(row).getByRole('button', { name: `Test ${rule.name}` }));

      await waitFor(() => expect(bodies).toHaveLength(1));
      expect(bodies[0]).toEqual({ dry_run: true, rule_ids: [rule.id] });
      // Dry run never surfaces the live-run confirm.
      expect(screen.queryByTestId('event-sync-run-confirm')).not.toBeInTheDocument();
    });

    it('Run on an event_sync row opens a confirm and does not run until confirmed', async () => {
      const user = userEvent.setup();
      const bodies = installRunCapture();
      const rule = pushEventSyncRule('ES Rule');
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => expect(screen.getByText('ES Rule')).toBeInTheDocument());
      const row = screen.getByText('ES Rule').closest('tr')!;

      await user.click(within(row).getByRole('button', { name: `Run ${rule.name}` }));

      // Confirm appears; nothing has run yet.
      expect(await screen.findByTestId('event-sync-run-confirm')).toBeInTheDocument();
      expect(bodies).toHaveLength(0);

      await user.click(screen.getByTestId('event-sync-run-confirm-btn'));

      await waitFor(() => expect(bodies).toHaveLength(1));
      expect(bodies[0]).toEqual({ dry_run: false, rule_ids: [rule.id] });
    });

    it('cancelling the event_sync run confirm does not run', async () => {
      const user = userEvent.setup();
      const bodies = installRunCapture();
      const rule = pushEventSyncRule('ES Rule');
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => expect(screen.getByText('ES Rule')).toBeInTheDocument());
      const row = screen.getByText('ES Rule').closest('tr')!;

      await user.click(within(row).getByRole('button', { name: `Run ${rule.name}` }));
      await user.click(await screen.findByRole('button', { name: /cancel/i }));

      await waitFor(() =>
        expect(screen.queryByTestId('event-sync-run-confirm')).not.toBeInTheDocument()
      );
      expect(bodies).toHaveLength(0);
    });

    it('Test on an event_sync row with refresh_providers_before_run routes through a confirm that warns Test is not zero-write (bead y8yby)', async () => {
      const user = userEvent.setup();
      const bodies = installRunCapture();
      const rule = pushEventSyncRule('ES Refresh Rule', {
        refresh_providers_before_run: true,
      });
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => expect(screen.getByText('ES Refresh Rule')).toBeInTheDocument());
      const row = screen.getByText('ES Refresh Rule').closest('tr')!;

      await user.click(within(row).getByRole('button', { name: `Test ${rule.name}` }));

      // A confirm appears (Test is no longer zero-write) and nothing has run.
      expect(await screen.findByTestId('event-sync-run-confirm')).toBeInTheDocument();
      expect(
        screen.getByTestId('event-sync-test-refresh-warning')
      ).toBeInTheDocument();
      expect(bodies).toHaveLength(0);

      await user.click(screen.getByTestId('event-sync-run-confirm-btn'));

      await waitFor(() => expect(bodies).toHaveLength(1));
      // Still a dry run — the refresh happens server-side, no attaches.
      expect(bodies[0]).toEqual({ dry_run: true, rule_ids: [rule.id] });
    });

    it('Run confirm on a refresh-before-run rule notes the pre-refresh (bead y8yby)', async () => {
      const user = userEvent.setup();
      installRunCapture();
      const rule = pushEventSyncRule('ES Refresh Rule', {
        refresh_providers_before_run: true,
      });
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => expect(screen.getByText('ES Refresh Rule')).toBeInTheDocument());
      const row = screen.getByText('ES Refresh Rule').closest('tr')!;

      await user.click(within(row).getByRole('button', { name: `Run ${rule.name}` }));

      expect(await screen.findByTestId('event-sync-run-confirm')).toBeInTheDocument();
      expect(
        screen.getByTestId('event-sync-run-refresh-note')
      ).toBeInTheDocument();
    });

    it('a standard rule Run runs directly with no confirm (parity)', async () => {
      const user = userEvent.setup();
      const bodies = installRunCapture();
      const rule = createMockChannelPipelineRule({ name: 'Std Rule', enabled: true });
      mockDataStore.channelPipelineRules.push(rule);
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => expect(screen.getByText('Std Rule')).toBeInTheDocument());
      const row = screen.getByText('Std Rule').closest('tr')!;

      await user.click(within(row).getByRole('button', { name: `Run ${rule.name}` }));

      await waitFor(() => expect(bodies).toHaveLength(1));
      expect(bodies[0]).toEqual({ dry_run: false, rule_ids: [rule.id] });
      expect(screen.queryByTestId('event-sync-run-confirm')).not.toBeInTheDocument();
    });

    it('disables the per-rule Run/Test buttons while a run is in flight', async () => {
      const user = userEvent.setup();
      // Hold the run so the in-flight (running) state is observable, then let
      // it finish before the test ends (bead bkhf7).
      let releaseRun!: () => void;
      const runHeld = new Promise<void>(resolve => { releaseRun = resolve; });
      server.use(
        http.post('/api/channel-pipeline/run', async () => {
          await runHeld;
          const execution = createMockChannelPipelineExecution({
            mode: 'dry_run', status: 'completed', channels_created: 0,
          });
          mockDataStore.channelPipelineExecutions.unshift(execution);
          return HttpResponse.json(
            { execution_id: execution.id, status: 'running', message: 'started' },
            { status: 202 }
          );
        })
      );
      const rule = pushEventSyncRule('ES Rule');
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => expect(screen.getByText('ES Rule')).toBeInTheDocument());
      const row = screen.getByText('ES Rule').closest('tr')!;

      // Fire the confirm-free dry run, then assert both icons go disabled.
      await user.click(within(row).getByRole('button', { name: `Test ${rule.name}` }));

      await waitFor(() => {
        expect(within(row).getByRole('button', { name: `Run ${rule.name}` })).toBeDisabled();
        expect(within(row).getByRole('button', { name: `Test ${rule.name}` })).toBeDisabled();
      });

      releaseRun();
      expect(await screen.findByText(/event sync dry run complete/i)).toBeInTheDocument();
      await waitFor(() => {
        expect(within(row).getByRole('button', { name: `Run ${rule.name}` })).toBeEnabled();
        expect(within(row).getByRole('button', { name: `Test ${rule.name}` })).toBeEnabled();
      });
    });

    it('event_sync run completion points the operator to Execution History', async () => {
      const user = userEvent.setup();
      installRunCapture();
      const rule = pushEventSyncRule('ES Rule');
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => expect(screen.getByText('ES Rule')).toBeInTheDocument());
      const row = screen.getByText('ES Rule').closest('tr')!;

      await user.click(within(row).getByRole('button', { name: `Run ${rule.name}` }));
      await user.click(screen.getByTestId('event-sync-run-confirm-btn'));

      // Not "Created 0 channels" — event_sync feedback points to the details.
      // (Match the toast phrase specifically; the "Execution History" section
      // header is always present and would otherwise collide.)
      await waitFor(() => {
        expect(
          screen.getByText(/event sync run complete.*execution history for attach details/i)
        ).toBeInTheDocument();
      });
      expect(screen.queryByText(/created 0 channels/i)).not.toBeInTheDocument();
    });
  });

  describe('execution history', () => {
    it('shows persisted rule names and explicit multi-rule/full-pipeline scopes from history fixtures', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ id: 41, name: 'Renamed Sports Rule' }),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          id: 101,
          rule_id: 41,
          rule_name: 'Original Sports Rule',
          run_scope: 'single',
        }),
        createMockChannelPipelineExecution({
          id: 102,
          run_scope: 'selected',
          selected_rule_ids: [4, 9],
          selected_rule_integrity: 'valid',
          selected_rule_outcomes: [
            { rule_id: 4, rule_name: 'First Rule', rule_kind: 'standard', status: 'completed' },
            { rule_id: 9, rule_name: 'Second Rule', rule_kind: 'event_sync', status: 'completed' },
          ],
        }),
        createMockChannelPipelineExecution({
          id: 103,
          rule_id: null,
          rule_name: 'Deleted Rule Snapshot',
          run_scope: 'single',
        }),
        createMockChannelPipelineExecution({
          id: 104,
          rule_id: null,
          rule_name: null,
          run_scope: 'all',
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      const historyRows = await screen.findAllByTestId('execution-item');

      const expectedScopes = [
        'Original Sports Rule',
        'Selected Rules: First Rule, Second Rule',
        'Deleted Rule Snapshot',
        'Full Pipeline (all enabled rules)',
      ];
      for (const [index, expectedScope] of expectedScopes.entries()) {
        await user.click(within(historyRows[index]).getByRole('button', { name: /view details/i }));
        const dialog = within(screen.getByRole('dialog', { name: 'Execution Details' }));
        expect(dialog.getByText('Rule Name:').closest('.detail-row')).toHaveTextContent(expectedScope);
        await user.click(dialog.getByRole('button', { name: 'Close' }));
      }

      expect(screen.queryByText('Renamed Sports Rule')).toBeInTheDocument();
    });

    it('labels selected-rule history and names its scope', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          run_scope: 'selected',
          selected_rule_ids: [4, 9],
          selected_rule_outcomes: [
            { rule_id: 4, rule_name: 'First', rule_kind: 'standard', status: 'completed', match_count: 3, error_count: 0 },
            { rule_id: 9, rule_name: 'Second', rule_kind: 'event_sync', status: 'completed_with_errors', attach_count: 1, error_count: 2 },
          ],
          selected_rule_integrity: 'valid',
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);

      expect(await screen.findByText('Selected Rules (2)')).toBeInTheDocument();
      expect(screen.getByText(/first.*completed.*3 matched.*0 errors/i)).toBeInTheDocument();
      expect(screen.getByText(/second.*completed with errors.*1 attached.*2 errors/i)).toBeInTheDocument();
    });

    it('renders corrupt selected audit data as unavailable, never zero rules', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          run_scope: 'selected',
          selected_rule_integrity: 'corrupt',
          selected_rule_ids: [],
          selected_rule_outcomes: [],
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);

      expect(await screen.findByText('Selected Rules (data corrupt)')).toBeInTheDocument();
      expect(screen.getByText(/selected rule outcome data is unavailable or corrupt/i)).toBeInTheDocument();
      expect(screen.queryByText('Selected Rules (0)')).not.toBeInTheDocument();
    });

    it('shows selected rule skip and cap facts in execution details', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          run_scope: 'selected',
          selected_rule_integrity: 'valid',
          selected_rule_ids: [4, 9],
          selected_rule_outcomes: [
            {
              rule_id: 4, rule_name: 'Fetch skipped', rule_kind: 'event_sync',
              status: 'skipped', attach_count: 0, error_count: 1,
              skip_reason: 'secondary stream fetch failed',
            },
            {
              rule_id: 9, rule_name: 'Promotion capped', rule_kind: 'event_sync',
              status: 'capped', attach_count: 2, error_count: 0,
              cap_reason: 'promotion cap reached',
            },
          ],
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /view details/i }));

      const dialog = within(screen.getByRole('dialog', { name: 'Execution Details' }));
      expect(dialog.getByText(/fetch skipped.*skipped.*0 attached.*1 error/i)).toBeInTheDocument();
      expect(dialog.getByText(/secondary stream fetch failed/i)).toBeInTheDocument();
      expect(dialog.getByText(/promotion capped.*capped.*2 attached.*0 errors/i)).toBeInTheDocument();
      expect(dialog.getByText(/promotion cap reached/i)).toBeInTheDocument();
    });

    it('displays execution history', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', channels_created: 5 }),
        createMockChannelPipelineExecution({ status: 'completed', channels_created: 3 })
      );

      renderWithProviders(<ChannelPipelineTab />);

      // Click to show history
      await waitFor(() => {
        const historySection = screen.getByText(/execution history/i);
        expect(historySection).toBeInTheDocument();
      });
    });

    it('shows execution status badges', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed' }),
        createMockChannelPipelineExecution({ status: 'failed' }),
        createMockChannelPipelineExecution({ status: 'rolled_back' })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText(/completed/i)).toBeInTheDocument();
        expect(screen.getByText(/failed/i)).toBeInTheDocument();
        expect(screen.getByText(/rolled.*back/i)).toBeInTheDocument();
      });
    });

    it('allows viewing execution details', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ streams_matched: 25, channels_created: 10 })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /view details/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /view details/i }));

      // Detail rows have label and value in separate elements
      await waitFor(() => {
        expect(screen.getByText(/streams matched/i)).toBeInTheDocument();
        expect(screen.getByText('25')).toBeInTheDocument();
        expect(screen.getByText(/channels created/i)).toBeInTheDocument();
        expect(screen.getByText('10')).toBeInTheDocument();
      });
    });

    // enhancedchannelmanager-du3pj: dry-run runs use hypothetical vocabulary in
    // the standard (non-Event-Sync) history row and Execution Details; live
    // runs keep actual-outcome wording.
    describe('dry-run vocabulary (du3pj)', () => {
      const counts = {
        streams_matched: 126, channels_created: 124, channels_updated: 4,
        streams_skipped: 2, streams_excluded: 1, groups_created: 3,
      };

      it('history row: a dry run reads would-match/would-create, never "created"', async () => {
        mockDataStore.channelPipelineExecutions.push(
          createMockChannelPipelineExecution({ mode: 'dry_run', ...counts }),
        );
        const { container } = renderWithProviders(<ChannelPipelineTab />);
        await waitFor(() => {
          expect(container.querySelector('.execution-stats')).not.toBeNull();
        });
        const stats = container.querySelector('.execution-stats')!.textContent ?? '';
        expect(stats).toBe(
          '126 would match, 4 would merge, 124 would create, 2 would skip, 1 would exclude',
        );
        expect(stats).not.toMatch(/\b(matched|created|merged|skipped|excluded)\b/);
      });

      it('history row: a live run keeps actual-outcome wording', async () => {
        mockDataStore.channelPipelineExecutions.push(
          createMockChannelPipelineExecution({ mode: 'execute', ...counts }),
        );
        const { container } = renderWithProviders(<ChannelPipelineTab />);
        await waitFor(() => {
          expect(container.querySelector('.execution-stats')).not.toBeNull();
        });
        expect(container.querySelector('.execution-stats')!.textContent).toBe(
          '126 matched, 4 merged, 124 created, 2 skipped, 1 excluded',
        );
      });

      it('details: a dry run labels every result count as hypothetical', async () => {
        const user = userEvent.setup();
        mockDataStore.channelPipelineExecutions.push(
          createMockChannelPipelineExecution({ mode: 'dry_run', ...counts }),
        );
        renderWithProviders(<ChannelPipelineTab />);
        await user.click(await screen.findByRole('button', { name: /view details/i }));
        const dialog = within(await screen.findByRole('dialog', { name: 'Execution Details' }));
        expect(dialog.getByText('Streams That Would Match:')).toBeInTheDocument();
        expect(dialog.getByText('Channels That Would Be Created:')).toBeInTheDocument();
        expect(dialog.getByText('Channels That Would Be Updated:')).toBeInTheDocument();
        expect(dialog.getByText('Groups That Would Be Created:')).toBeInTheDocument();
        expect(dialog.getByText('Streams That Would Be Skipped:')).toBeInTheDocument();
        expect(dialog.getByText('Streams That Would Be Excluded:')).toBeInTheDocument();
        // Evaluated is a real count (streams were actually read), unchanged.
        expect(dialog.getByText('Streams Evaluated:')).toBeInTheDocument();
        expect(dialog.queryByText('Channels Created:')).toBeNull();
        expect(dialog.queryByText('Streams Matched:')).toBeNull();
      });

      it('details: a live run keeps actual-outcome labels', async () => {
        const user = userEvent.setup();
        mockDataStore.channelPipelineExecutions.push(
          createMockChannelPipelineExecution({ mode: 'execute', ...counts }),
        );
        renderWithProviders(<ChannelPipelineTab />);
        await user.click(await screen.findByRole('button', { name: /view details/i }));
        const dialog = within(await screen.findByRole('dialog', { name: 'Execution Details' }));
        expect(dialog.getByText('Streams Matched:')).toBeInTheDocument();
        expect(dialog.getByText('Channels Created:')).toBeInTheDocument();
        expect(dialog.getByText('Channels Updated:')).toBeInTheDocument();
        expect(dialog.getByText('Groups Created:')).toBeInTheDocument();
        expect(dialog.getByText('Streams Skipped:')).toBeInTheDocument();
        expect(dialog.getByText('Streams Excluded:')).toBeInTheDocument();
        expect(dialog.queryByText(/would/i)).toBeNull();
      });
    });

    it('requests log filters from the server and renders a filtered empty state', async () => {
      const user = userEvent.setup();
      const execution = createMockChannelPipelineExecution({
        id: 844,
        execution_log: [
          {
            stream_id: 1,
            stream_name: 'Recent stream',
            rules_evaluated: [],
            actions_executed: [{ type: 'skip', description: 'Skipped', success: true }],
          },
          {
            stream_id: 2,
            stream_name: 'Another stream',
            rules_evaluated: [],
            actions_executed: [{ type: 'create_channel', description: 'Created', success: true }],
          },
          {
            stream_id: 3,
            stream_name: 'Third stream',
            rules_evaluated: [],
            actions_executed: [{ type: 'merge_stream', description: 'Merged', success: true }],
          },
          {
            stream_id: 4,
            stream_name: 'Fourth stream',
            rules_evaluated: [],
            actions_executed: [{ type: 'assign_epg', description: 'Assigned', success: true }],
          },
        ],
      });
      mockDataStore.channelPipelineExecutions.push(execution);
      const requestedSearches: string[] = [];
      let releaseFilteredResponse: (() => void) | undefined;
      let markFilterRequested: (() => void) | undefined;
      const filterRequested = new Promise<void>(resolve => { markFilterRequested = resolve; });
      const filteredResponseReleased = new Promise<void>(resolve => { releaseFilteredResponse = resolve; });
      server.use(
        http.get('/api/channel-pipeline/executions/:id', async ({ request }) => {
          const url = new URL(request.url);
          const search = url.searchParams.get('log_search') ?? '';
          requestedSearches.push(search);
          if (search) {
            markFilterRequested?.();
            await filteredResponseReleased;
          }
          const entries = search ? [] : execution.execution_log;
          return HttpResponse.json({
            ...execution,
            execution_log: entries,
            execution_log_total: 4,
            execution_log_filtered_total: entries?.length ?? 0,
            execution_log_filter_counts: { created: 1, merged: 1, updated: 0, removed: 0, excluded: 0, skipped: 1, assigned: 1, errors: 0 },
            execution_log_limit: 500,
            execution_log_offset: 0,
          });
        })
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /view details/i }));
      const search = await screen.findByPlaceholderText('Search streams...');
      await user.type(search, 'missing %_ stream');

      await filterRequested;
      expect(await screen.findByText('Filtering execution log...')).toBeInTheDocument();
      releaseFilteredResponse?.();
      expect(await screen.findByText('No execution log entries match these filters.')).toBeInTheDocument();
      expect(requestedSearches).toContain('missing %_ stream');
    });

    it('sends the selected category chips in the execution-log request', async () => {
      const user = userEvent.setup();
      const execution = createMockChannelPipelineExecution({
        id: 846,
        execution_log: [
          {
            stream_id: 1,
            stream_name: 'Created stream',
            rules_evaluated: [],
            actions_executed: [{ type: 'create_channel', description: 'Created', success: true }],
          },
          {
            stream_id: 2,
            stream_name: 'Skipped stream',
            rules_evaluated: [],
            actions_executed: [{ type: 'skip', description: 'Skipped', success: true }],
          },
        ],
      });
      mockDataStore.channelPipelineExecutions.push(execution);
      const requestedCategories: Array<string | null> = [];
      server.use(
        http.get('/api/channel-pipeline/executions/:id', ({ request }) => {
          const categories = new URL(request.url).searchParams.get('log_categories');
          requestedCategories.push(categories);
          return HttpResponse.json({
            ...execution,
            execution_log_total: 2,
            execution_log_filtered_total: 2,
            execution_log_filter_counts: { created: 1, skipped: 1 },
            execution_log_limit: 500,
            execution_log_offset: 0,
          });
        })
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /view details/i }));

      const createdChip = await screen.findByText('Created', { selector: 'button.log-filter-chip' });
      await waitFor(() => {
        expect(createdChip).toHaveClass('active');
        expect(requestedCategories.length).toBeGreaterThanOrEqual(2);
      });
      requestedCategories.length = 0;

      await user.click(createdChip);

      await waitFor(() => expect(requestedCategories).toContain('skipped'));
    });

    it('shows filter request errors instead of stale execution-log results', async () => {
      const user = userEvent.setup();
      const execution = createMockChannelPipelineExecution({
        id: 845,
        execution_log: Array.from({ length: 4 }, (_, index) => ({
          stream_id: index + 1,
          stream_name: `Stream ${index + 1}`,
          rules_evaluated: [],
          actions_executed: [{ type: 'skip', description: 'Skipped', success: true }],
        })),
      });
      mockDataStore.channelPipelineExecutions.push(execution);
      server.use(
        http.get('/api/channel-pipeline/executions/:id', ({ request }) => {
          const search = new URL(request.url).searchParams.get('log_search');
          if (search) {
            return HttpResponse.json({ detail: 'Filter unavailable' }, { status: 500 });
          }
          return HttpResponse.json({
            ...execution,
            execution_log_total: 4,
            execution_log_filtered_total: 4,
            execution_log_filter_counts: { skipped: 4 },
            execution_log_limit: 500,
            execution_log_offset: 0,
          });
        })
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /view details/i }));
      await user.type(await screen.findByPlaceholderText('Search streams...'), 'fails');

      expect(await screen.findByRole('alert')).toHaveTextContent('Filter unavailable');
      expect(screen.queryByText('Stream 1')).not.toBeInTheDocument();
    });

    it('ignores a stale slower filter response', async () => {
      const user = userEvent.setup();
      const execution = createMockChannelPipelineExecution({
        id: 846,
        execution_log: Array.from({ length: 4 }, (_, index) => ({
          stream_id: index + 1,
          stream_name: `Stream ${index + 1}`,
          rules_evaluated: [],
          actions_executed: [{ type: 'skip', description: 'Skipped', success: true }],
        })),
      });
      mockDataStore.channelPipelineExecutions.push(execution);
      let markSlowRequested: (() => void) | undefined;
      let releaseSlowResponse: (() => void) | undefined;
      const slowRequested = new Promise<void>(resolve => { markSlowRequested = resolve; });
      const slowResponseReleased = new Promise<void>(resolve => { releaseSlowResponse = resolve; });
      server.use(
        http.get('/api/channel-pipeline/executions/:id', async ({ request }) => {
          const search = new URL(request.url).searchParams.get('log_search') ?? '';
          if (search === 'slow') {
            markSlowRequested?.();
            await slowResponseReleased;
          }
          const streamName = search === 'slow' ? 'Stale slow result' : search === 'fast' ? 'Current fast result' : 'Initial result';
          return HttpResponse.json({
            ...execution,
            execution_log: [{
              stream_id: search === 'slow' ? 10 : search === 'fast' ? 11 : 9,
              stream_name: streamName,
              rules_evaluated: [],
              actions_executed: [{ type: 'skip', description: 'Skipped', success: true }],
            }],
            execution_log_total: 4,
            execution_log_filtered_total: 1,
            execution_log_filter_counts: { skipped: 4 },
            execution_log_limit: 500,
            execution_log_offset: 0,
          });
        })
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /view details/i }));
      const search = await screen.findByPlaceholderText('Search streams...');
      await user.type(search, 'slow');
      await slowRequested;
      await user.clear(search);
      await user.type(search, 'fast');

      expect(await screen.findByText('Current fast result')).toBeInTheDocument();
      releaseSlowResponse?.();
      await new Promise(resolve => setTimeout(resolve, 50));
      expect(screen.getByText('Current fast result')).toBeInTheDocument();
      expect(screen.queryByText('Stale slow result')).not.toBeInTheDocument();
    });

    it('surfaces disabled-normalization-group warnings in execution details', async () => {
      // enhancedchannelmanager-e8p1h: a run that referenced a disabled
      // normalization group must show a prominent, actionable warning so the
      // operator knows normalization silently applied nothing.
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          streams_matched: 25,
          channels_created: 0,
          warnings: [
            {
              rule_id: 7,
              rule_name: 'Movie Channels',
              disabled_groups: [
                { id: 2, name: 'Country Prefixes', missing: false },
              ],
            },
          ],
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /view details/i })).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /view details/i }));

      await waitFor(() => {
        expect(screen.getByText(/normalization applied no changes/i)).toBeInTheDocument();
        // Names the offending rule and disabled group, and tells them to enable it.
        expect(screen.getByText('Movie Channels')).toBeInTheDocument();
        expect(screen.getByText(/country prefixes/i)).toBeInTheDocument();
        expect(screen.getByText(/settings.*normalization/i)).toBeInTheDocument();
      });
    });

    it('does not show the normalization warning when there are no warnings', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ streams_matched: 25, channels_created: 10 }),
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /view details/i })).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /view details/i }));

      await waitFor(() => {
        expect(screen.getByText(/streams matched/i)).toBeInTheDocument();
      });
      expect(screen.queryByText(/normalization applied no changes/i)).toBeNull();
    });

    // y3m6o.1 review (Blocker 3): the run `warnings` array is heterogeneous.
    // A non_reversible_profile_changes warning has no rule_name/disabled_groups,
    // so the old code produced a FALSE "Normalization applied no changes:
    // undefined ..." toast and crashed the details renderer on disabled_groups.
    const NON_REVERSIBLE_MSG =
      'This run changed channel-profile membership on 4 channel(s). ' +
      'Channel-profile membership has no reversible previous state, so ' +
      'Rollback and Undo will NOT restore it.';

    const nonReversibleWarning = () => ({
      type: 'non_reversible_profile_changes' as const,
      count: 4,
      channel_ids: [1, 2, 3, 4],
      message: NON_REVERSIBLE_MSG,
    });

    const disabledNormWarning = () => ({
      type: 'disabled_normalization_group' as const,
      rule_id: 7,
      rule_name: 'Movie Channels',
      disabled_groups: [{ id: 2, name: 'Country Prefixes', missing: false }],
    });

    it('clean run with only a non_reversible warning: shows its own copy, not a false normalization toast', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'Profile Rule', enabled: true }),
      );
      // Override run: clean `completed` run that only changed profile membership.
      server.use(
        http.post('/api/channel-pipeline/run', async () => {
          const execution = createMockChannelPipelineExecution({
            mode: 'execute',
            status: 'completed',
            channels_created: 0,
            streams_matched: 4,
            warnings: [nonReversibleWarning()],
          });
          mockDataStore.channelPipelineExecutions.unshift(execution);
          return HttpResponse.json(
            { execution_id: execution.id, status: 'running', message: 'started' },
            { status: 202 },
          );
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => {
        expect(screen.getByText('Profile Rule')).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /^run$/i }));

      // The non-reversible disclosure toast (its own operator copy) appears.
      await waitFor(() => {
        expect(
          screen.getByText(/rollback and undo will not restore it/i),
        ).toBeInTheDocument();
      });
      // And NO false normalization toast (the bug: "...no changes: undefined").
      expect(
        screen.queryByText(/normalization applied no changes/i),
      ).toBeNull();
      expect(screen.queryByText(/undefined/i)).toBeNull();
    });

    it('hard-failed run with a disabled-norm warning: shows only the error toast, not the normalization toast (Should-Fix C)', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'Norm Rule', enabled: true }),
      );
      // Override run: a HARD-FAILED run that also carries a disabled-norm warning.
      server.use(
        http.post('/api/channel-pipeline/run', async () => {
          const execution = createMockChannelPipelineExecution({
            mode: 'execute',
            status: 'failed',
            channels_created: 0,
            streams_matched: 0,
            warnings: [disabledNormWarning()],
          });
          mockDataStore.channelPipelineExecutions.unshift(execution);
          return HttpResponse.json(
            { execution_id: execution.id, status: 'running', message: 'started' },
            { status: 202 },
          );
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => {
        expect(screen.getByText('Norm Rule')).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /^run$/i }));

      // The error toast surfaces (a hard-failed run reports "Pipeline failed").
      await waitFor(() => {
        expect(screen.getByText(/pipeline failed/i)).toBeInTheDocument();
      });
      // The "Normalization applied no changes" toast must NOT stack on top of a
      // hard failure — the guard restricts it to succeeded/completedWithErrors.
      expect(
        screen.queryByText(/normalization applied no changes/i),
      ).toBeNull();
    });

    it('expanded execution details with a non_reversible warning: renders its copy without crashing', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          streams_matched: 4,
          channels_created: 0,
          status: 'completed',
          has_non_reversible_profile_changes: true,
          warnings: [nonReversibleWarning()],
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => {
        expect(screen.getByRole('button', { name: /view details/i })).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /view details/i }));

      await waitFor(() => {
        // Its own disclosure copy (count + message), no disabled_groups crash.
        expect(
          screen.getByText(/channel-profile membership changed on 4 channels/i),
        ).toBeInTheDocument();
        expect(
          screen.getByText(/rollback and undo will not restore it/i),
        ).toBeInTheDocument();
      });
      // The normalization banner must NOT appear for a pure non_reversible run.
      expect(
        screen.queryByText(/normalization applied no changes/i),
      ).toBeNull();
    });

    it('mixed warnings in execution details: renders BOTH the normalization banner and the non_reversible disclosure', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          streams_matched: 25,
          channels_created: 0,
          status: 'completed',
          has_non_reversible_profile_changes: true,
          warnings: [disabledNormWarning(), nonReversibleWarning()],
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => {
        expect(screen.getByRole('button', { name: /view details/i })).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /view details/i }));

      await waitFor(() => {
        // Normalization variant still renders (rule + disabled group).
        expect(screen.getByText(/normalization applied no changes/i)).toBeInTheDocument();
        expect(screen.getByText('Movie Channels')).toBeInTheDocument();
        expect(screen.getByText(/country prefixes/i)).toBeInTheDocument();
        // Non-reversible variant also renders alongside it.
        expect(
          screen.getByText(/channel-profile membership changed on 4 channels/i),
        ).toBeInTheDocument();
      });
    });

    // GH #1018: a dry run previewed as the M3U-refresh trigger predicts the
    // streams that run would defer behind pending merges. The prediction is
    // persisted as a warning and must read as PREDICTED, never as applied.
    const PREDICTED_DEFERRAL_MSG =
      'PREDICTED: 2 streams would be deferred by pending merges (no channel ' +
      'would be created) — rows: 7. Nothing was queued; a live M3U-refresh ' +
      'run with the same rules, streams, channels and queue would defer these ' +
      'streams until the rows are resolved in Pending Merges.';

    const predictedDeferralWarning = () => ({
      type: 'pending_merge_deferral_predicted' as const,
      predicted: true as const,
      stream_count: 2,
      action_count: 2,
      pending_merge_ids: [7],
      new_row_count: 0,
      message: PREDICTED_DEFERRAL_MSG,
    });

    it('expanded dry-run details with a predicted deferral: renders a predicted banner with the blocking rows', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          mode: 'dry_run',
          triggered_by: 'm3u_refresh',
          streams_matched: 2,
          channels_created: 0,
          status: 'completed',
          warnings: [predictedDeferralWarning()],
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => {
        expect(screen.getByRole('button', { name: /view details/i })).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /view details/i }));

      await waitFor(() => {
        expect(
          screen.getByText(/predicted: 2 streams would be deferred by pending merges/i, {
            selector: '.norm-warning-title',
          }),
        ).toBeInTheDocument();
      });
      expect(screen.getByText(/blocking pending-merge rows: 7/i)).toBeInTheDocument();
      expect(screen.getByText(/nothing was queued/i)).toBeInTheDocument();
      expect(
        screen.queryByText(/normalization applied no changes/i),
      ).toBeNull();
    });

    // enhancedchannelmanager-7wuhd: event_sync runs need an event_sync-aware
    // summary — the standard evaluated/matched/created counters are
    // structurally 0 for them and read as "nothing happened".
    const eventSyncSummary = (over = {}) => [{
      rule_id: 7,
      rule_name: 'NFL Sunday',
      secondary_streams: 12,
      attached: 3,
      already_attached: 6,
      ambiguous_skipped: 1,
      unmatched: 2,
      parse_failed: 0,
      attach_errors: 0,
      ...over,
    }];

    it('renders an event_sync-aware summary and drops Channels Created', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          is_event_sync: true,
          streams_evaluated: 0,
          streams_matched: 0,
          channels_created: 0,
          event_sync_summary: eventSyncSummary(),
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => {
        expect(screen.getByRole('button', { name: /view details/i })).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /view details/i }));

      await waitFor(() => {
        expect(screen.getByText(/secondary streams evaluated/i)).toBeInTheDocument();
      });
      // Scope to the details dialog — the compact list chip also carries
      // event_sync words (e.g. "already attached").
      const dialog = within(screen.getByRole('dialog', { name: 'Execution Details' }));
      expect(dialog.getByText(/^attached:?$/i)).toBeInTheDocument();
      expect(dialog.getByText(/^already attached:?$/i)).toBeInTheDocument();
      expect(dialog.getByText(/ambiguous/i)).toBeInTheDocument();
      expect(dialog.getByText(/^unmatched:?$/i)).toBeInTheDocument();
      // Standard counters are gone for a pure event_sync run.
      expect(dialog.queryByText(/channels created/i)).toBeNull();
      expect(dialog.queryByText(/streams matched/i)).toBeNull();
      // Exact match: the event_sync block's "Secondary Streams Evaluated:"
      // contains this substring, so only the standard label must be absent.
      expect(dialog.queryByText('Streams Evaluated:')).toBeNull();
    });

    it('shows the fully-in-sync success banner when everything is already attached', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          is_event_sync: true,
          streams_evaluated: 0,
          streams_matched: 0,
          channels_created: 0,
          event_sync_summary: eventSyncSummary({
            attached: 0,
            already_attached: 9,
            ambiguous_skipped: 0,
            unmatched: 0,
            parse_failed: 0,
          }),
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => {
        expect(screen.getByRole('button', { name: /view details/i })).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /view details/i }));

      await waitFor(() => {
        expect(screen.getByTestId('event-sync-fully-in-sync')).toBeInTheDocument();
      });
      expect(screen.getByText(/fully in sync/i)).toBeInTheDocument();
      expect(screen.getByText(/9 streams already attached/i)).toBeInTheDocument();
    });

    it('does not show the fully-in-sync banner when there is new work', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          is_event_sync: true,
          event_sync_summary: eventSyncSummary({ attached: 2, already_attached: 3, ambiguous_skipped: 0, unmatched: 0, parse_failed: 0 }),
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => {
        expect(screen.getByRole('button', { name: /view details/i })).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /view details/i }));

      await waitFor(() => {
        expect(screen.getByText(/secondary streams evaluated/i)).toBeInTheDocument();
      });
      expect(screen.queryByTestId('event-sync-fully-in-sync')).toBeNull();
    });

    it('uses "Would Attach" wording for a dry-run event_sync execution', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          mode: 'dry_run',
          is_event_sync: true,
          event_sync_summary: eventSyncSummary(),
        }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => {
        expect(screen.getByRole('button', { name: /view details/i })).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /view details/i }));

      await waitFor(() => {
        expect(screen.getByText(/secondary streams evaluated/i)).toBeInTheDocument();
      });
      const dialog = within(screen.getByRole('dialog', { name: 'Execution Details' }));
      expect(dialog.getByText(/^would attach:?$/i)).toBeInTheDocument();
      expect(dialog.queryByText(/^attached:?$/i)).toBeNull();
    });

    it('keeps the standard summary for a standard (non-event_sync) execution', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ streams_matched: 25, channels_created: 10 }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => {
        expect(screen.getByRole('button', { name: /view details/i })).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /view details/i }));

      await waitFor(() => {
        expect(screen.getByText(/channels created/i)).toBeInTheDocument();
      });
      // No event_sync block for a standard run.
      expect(screen.queryByText(/secondary streams evaluated/i)).toBeNull();
      expect(screen.queryByTestId('event-sync-fully-in-sync')).toBeNull();
    });

    it('allows rolling back an execution', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /rollback/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /rollback/i }));

      // Confirm rollback
      await waitForRollbackConfirmReady();

      await confirmRollback(user);

      await waitFor(() => {
        expect(screen.getByText(/rolled.*back/i)).toBeInTheDocument();
      });
    });

    // y3m6o.1 review (Finding 3): rollback/undo must DISCLOSE that
    // channel-profile membership will not be restored when the run mutated it.
    it('discloses non-reversible profile changes in the rollback confirm', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          status: 'completed_with_errors',
          mode: 'execute',
          has_non_reversible_profile_changes: true,
        })
      );

      renderWithProviders(<ChannelPipelineTab />);

      const rollbackBtn = await screen.findByRole('button', { name: /rollback/i });
      // Tooltip discloses membership will not be restored.
      expect(rollbackBtn.title).toMatch(/channel-profile membership.*not be restored/i);

      await user.click(rollbackBtn);

      await waitFor(() => {
        expect(screen.getByTestId('rollback-profile-disclosure')).toBeInTheDocument();
      });
      expect(screen.getByTestId('rollback-profile-disclosure').textContent)
        .toMatch(/channel-profile membership/i);
    });

    it('omits the profile disclosure when the run made no profile changes', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          status: 'completed',
          mode: 'execute',
          has_non_reversible_profile_changes: false,
        })
      );

      renderWithProviders(<ChannelPipelineTab />);

      const rollbackBtn = await screen.findByRole('button', { name: /rollback/i });
      expect(rollbackBtn.title).not.toMatch(/channel-profile membership/i);

      await user.click(rollbackBtn);

      await waitForRollbackConfirmReady();
      expect(screen.queryByTestId('rollback-profile-disclosure')).toBeNull();
    });

    it('disables rollback for dry-run executions', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'dry_run' })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        const rollbackBtn = screen.queryByRole('button', { name: /rollback/i });
        expect(rollbackBtn).toBeNull(); // No rollback for dry runs
      });
    });

    // bead 09x38.9 gave Rollback an explanatory tooltip. bead h2oxl then hid
    // Rollback on snapshot-backed runs (option (b)) — so on the runs where it
    // still renders there is neither a snapshot nor an "Undo this run" sibling,
    // and the tooltip explains it is the only restore available for a
    // no-snapshot run rather than cross-referencing a button that isn't there.
    it('gives the Rollback button a tooltip explaining it is the only restore for a no-snapshot run', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute', has_snapshot: false })
      );

      renderWithProviders(<ChannelPipelineTab />);

      const rollbackBtn = await screen.findByRole('button', { name: /rollback/i });
      expect(rollbackBtn.title).toMatch(/this run's own recorded changes/i);
      expect(rollbackBtn.title).toMatch(/no pre-run snapshot/i);
      expect(rollbackBtn.title).toMatch(/only\s+restore available/i);
    });

    // bead h2oxl: Rollback (POST /rollback without confirm=true) 409s on
    // snapshot-backed runs, so option (b) hides it there — only "Undo this run"
    // (restore-snapshot?confirm=true) renders, which is the correct full-restore
    // action for a snapshot-backed run.
    it('hides Rollback on a snapshot-backed run and shows only "Undo this run"', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      // Undo this run is the correct affordance on a snapshot-backed run.
      expect(await screen.findByRole('button', { name: /undo this run/i })).toBeInTheDocument();
      // Rollback would 409, so it must not render here.
      expect(screen.queryByRole('button', { name: /rollback/i })).toBeNull();
    });

    // hjtln.25 (DI22-1): an abandoned run (killed mid-flight, moved there by
    // the startup reaper) must be revertible from the UI — "restart, then roll
    // back the abandoned run" is the documented escape for a run stuck running.
    it('offers "Recover from snapshot" on a snapshot-backed abandoned run', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'abandoned', mode: 'execute', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      const recover = await screen.findByRole('button', { name: /recover from snapshot/i });
      expect(recover.title).toMatch(/interrupted/i);
      expect(screen.queryByRole('button', { name: /rollback/i })).toBeNull();
    });

    // GH #1206: a graceful shutdown records the cut-off run as interrupted.
    // It recovers like an abandoned run, under its own label and tooltip.
    it('offers "Recover from snapshot" on a snapshot-backed interrupted run', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'interrupted', mode: 'execute', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      const recover = await screen.findByRole('button', { name: /recover from snapshot/i });
      expect(recover.title).toMatch(/interrupted by an ECM shutdown/i);
      expect(screen.queryByRole('button', { name: /rollback/i })).toBeNull();
      expect(screen.getByText('Interrupted')).toBeInTheDocument();
    });

    it('offers no revert on an interrupted run with no snapshot', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'interrupted', mode: 'execute', has_snapshot: false })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await screen.findByRole('button', { name: /view details/i });
      expect(screen.queryByRole('button', { name: /rollback/i })).toBeNull();
      expect(screen.queryByRole('button', { name: /recover from snapshot|undo this run/i })).toBeNull();
    });

    // hjtln.25 DI25-4: an abandoned run never recorded created/modified
    // entities (they are written only with a terminal status), so the legacy
    // per-run Rollback would always be refused. Without a snapshot there is
    // nothing the UI can revert.
    it('offers no revert on an abandoned run with no snapshot', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'abandoned', mode: 'execute', has_snapshot: false })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await screen.findByRole('button', { name: /view details/i });
      expect(screen.queryByRole('button', { name: /rollback/i })).toBeNull();
      expect(screen.queryByRole('button', { name: /recover from snapshot|undo this run/i })).toBeNull();
      expect(screen.queryByTestId('no-snapshot-indicator')).toBeNull();
    });

    // A capped run recorded the channels it created (and any it modified),
    // so it reverts like a completed run.
    it('offers "Undo this run" on a snapshot-backed capped run', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'capped', mode: 'execute', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      expect(await screen.findByRole('button', { name: /undo this run/i })).toBeInTheDocument();
    });

    it('offers Rollback on a capped run with no snapshot', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'capped', mode: 'execute', has_snapshot: false })
      );

      renderWithProviders(<ChannelPipelineTab />);

      expect(await screen.findByRole('button', { name: /rollback/i })).toBeInTheDocument();
    });

    it('offers no revert on an abandoned dry run', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'abandoned', mode: 'dry_run', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await screen.findByRole('button', { name: /view details/i });
      expect(screen.queryByRole('button', { name: /rollback/i })).toBeNull();
      expect(screen.queryByRole('button', { name: /recover from snapshot|undo this run/i })).toBeNull();
    });

    it('shows Rollback on a legacy no-snapshot run', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute', has_snapshot: false })
      );

      renderWithProviders(<ChannelPipelineTab />);

      // /rollback works on legacy runs, so Rollback still renders...
      expect(await screen.findByRole('button', { name: /rollback/i })).toBeInTheDocument();
      // ...and there is no snapshot-restore action to offer.
      expect(screen.queryByRole('button', { name: /undo this run/i })).toBeNull();
    });

    // Bead hjtln.30: the rollback restores logo, tvg_id, EPG and stream
    // profile even over a later change, so the confirmation says which
    // later changes it would overwrite before the operator confirms.
    it('warns, before confirming, which later field changes the rollback overwrites', async () => {
      const user = userEvent.setup();
      let rollbackCalled = false;
      const longTvg = `${'x'.repeat(70)}.tvg`;
      server.use(
        http.get('/api/channel-pipeline/executions/:id/rollback-preview', () =>
          HttpResponse.json({
            success: true, execution_id: 1, field_restores_checked: true,
            overwritten_field_changes: [
              {
                channelId: 3, channelName: 'CNN', field: 'tvg_id',
                replacedValue: longTvg, restoredValue: 'old.tvg', runValue: 'new.tvg',
                reason: 'changed_since_run',
              },
              {
                channelId: 3, channelName: 'CNN', field: 'epg_data_id',
                replacedValue: 17, restoredValue: 4, runValue: 88, reason: 'changed_since_run',
              },
            ],
            skipped_field_restores: [{
              channelId: 4, channelName: 'BBC', field: 'logo_id',
              previousValue: 5, reason: 'channel_deleted',
            }],
          }),
        ),
        http.post('/api/channel-pipeline/executions/:id/rollback', () => {
          rollbackCalled = true;
          return HttpResponse.json({ success: true, entities_removed: 0, entities_restored: 1 });
        }),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();

      const dialog = rollbackDialog();
      // Headings carry counts; each list is a table named by its heading.
      const overwrites = within(dialog).getByRole('table', { name: 'Changed after this run (2)' });
      expect(within(overwrites).getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
        'Channel', 'Field', 'Now', 'Restored to',
      ]);
      // Grouped by channel: one channel header spanning its two rows.
      expect(within(overwrites).getAllByRole('rowheader').map((h) => h.textContent)).toEqual(['CNN']);
      expect(overwrites).toHaveTextContent(/EPG #17/);
      expect(overwrites).toHaveTextContent(/EPG #4/);
      // A long value is cut, and the full value stays available.
      const cut = within(overwrites).getByTitle(`"${longTvg}"`);
      expect(cut.textContent).toContain('…');
      const skipped = within(dialog).getByRole('table', { name: 'Cannot be restored (1)' });
      expect(skipped).toHaveTextContent(/logo #5/);
      expect(skipped).toHaveTextContent(/no longer exists in Dispatcharr/);
      // The dialog's description is the short summary, not the lists.
      const summary = document.getElementById(dialog.getAttribute('aria-describedby')!);
      expect(summary).toHaveAttribute('role', 'status');
      expect(summary).toHaveTextContent(
        '2 later changes will be overwritten; 1 field cannot be restored.',
      );
      expect(rollbackCalled).toBe(false);

      await confirmRollback(user);
      await waitFor(() => expect(rollbackCalled).toBe(true));
    });

    it('keeps Rollback focusable but inert while the check runs, and says why', async () => {
      const user = userEvent.setup();
      let release: () => void = () => {};
      let rollbackCalled = false;
      server.use(
        http.get('/api/channel-pipeline/executions/:id/rollback-preview', async () => {
          await new Promise<void>((resolve) => { release = resolve; });
          return HttpResponse.json({
            success: true, execution_id: 1, field_restores_checked: true,
            overwritten_field_changes: [], skipped_field_restores: [],
          });
        }),
        http.post('/api/channel-pipeline/executions/:id/rollback', () => {
          rollbackCalled = true;
          return HttpResponse.json({ success: true, entities_removed: 0, entities_restored: 0 });
        }),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitFor(() => expect(rollbackConfirmButton()).toHaveAttribute('aria-disabled', 'true'));
      const button = rollbackConfirmButton();
      expect(button).not.toBeDisabled();
      expect(button).toHaveAccessibleDescription(/checking for changes made after this run/i);
      await user.click(button);
      expect(rollbackCalled).toBe(false);

      release();
      await waitForRollbackConfirmReady();
      expect(screen.getByRole('status')).toHaveTextContent('No later changes will be overwritten.');
    });

    it('keeps the plain confirmation when no later change would be overwritten', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();

      const dialog = rollbackDialog();
      expect(within(dialog).queryByRole('table')).toBeNull();
      expect(dialog).not.toHaveAttribute('aria-describedby');
    });

    it('alerts that the check failed, offers a retry, and still allows the rollback', async () => {
      const user = userEvent.setup();
      let calls = 0;
      server.use(
        http.get('/api/channel-pipeline/executions/:id/rollback-preview', () => {
          calls += 1;
          if (calls === 1) {
            return HttpResponse.json({ detail: 'Internal server error' }, { status: 500 });
          }
          return HttpResponse.json({
            success: true, execution_id: 1, field_restores_checked: true,
            overwritten_field_changes: [{
              channelId: 3, channelName: 'CNN', field: 'tvg_id',
              replacedValue: 'mine', restoredValue: 'old', runValue: 'new',
              reason: 'changed_since_run',
            }],
            skipped_field_restores: [],
          });
        }),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();

      expect(within(rollbackDialog()).getByRole('alert')).toHaveTextContent(
        /could not check\. if you continue, later edits to logo, tvg-id, epg or stream profile may be replaced/i,
      );
      await user.click(within(rollbackDialog()).getByRole('button', { name: /retry check/i }));
      expect(
        await within(rollbackDialog()).findByRole('table', { name: 'Changed after this run (1)' }),
      ).toBeInTheDocument();
      expect(within(rollbackDialog()).queryByRole('alert')).toBeNull();
    });

    // Bead 96wbv: a restored channel number another channel uses is listed
    // after the rollback too, beside the field lists.
    it('lists restored numbers another channel uses in the rollback results', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: true, entities_removed: 0, entities_restored: 1,
            skipped_number_restores: [],
            overwritten_field_changes: [], skipped_field_restores: [],
            number_collisions: [{
              channelId: 3, channelName: 'CNN', number: 105,
              otherChannelId: 77, otherChannelName: 'ESPN',
            }],
            number_collisions_checked: true,
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      expect(
        await screen.findByText('1 restored number already in use'),
      ).toBeInTheDocument();
      const results = await screen.findByRole('dialog', { name: 'Rollback Results' });
      // Review round 1 (UX3, UX6): heading label and plain channel name.
      const shared = within(results).getByRole('table', { name: 'Number already in use (1 channel)' });
      expect(within(shared).getAllByRole('cell').map((c) => c.textContent)).toEqual(['105', 'ESPN']);
      // Review round 1 (UX2): the results speak in the past tense.
      expect(results).toHaveTextContent(/so Rollback restored these numbers anyway/);
      expect(results).not.toHaveTextContent(/restores these numbers anyway/);
    });

    // Review round 1 (UX1): a duplicate-number check that could not run is
    // said after the rollback even when nothing else is listed.
    it('says when restored numbers could not be checked for duplicates', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: true, entities_removed: 0, entities_restored: 1,
            skipped_number_restores: [], overwritten_field_changes: [], skipped_field_restores: [],
            stream_list_changes: [], number_collisions: [], number_collisions_checked: false,
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      expect(
        await screen.findByText('restored numbers not checked for duplicates'),
      ).toBeInTheDocument();
      const results = await screen.findByRole('dialog', { name: 'Rollback Results' });
      expect(results).toHaveTextContent(/could not check whether the restored channel numbers are already used/i);
    });

    // Review M1 (round 1): replaced stream lists are listed after the rollback.
    it('lists the stream lists the rollback replaced, in the preview order', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: true, entities_removed: 0, entities_restored: 2,
            skipped_number_restores: [],
            overwritten_field_changes: [{
              channelId: 3, channelName: 'CNN', field: 'tvg_id', replacedValue: 'x',
              restoredValue: 'a', runValue: 'b', reason: 'changed_since_run',
            }],
            skipped_field_restores: [{
              channelId: 4, channelName: 'BBC', field: 'logo_id', previousValue: 5, reason: 'channel_deleted',
            }],
            stream_list_changes: [{
              channelId: 3, channelName: 'CNN', removedStreams: [{ id: 12 }], restoredStreams: [], orderOnly: false,
            }],
            number_collisions: [{ channelId: 3, channelName: 'CNN', number: 9, otherChannelId: 7, otherChannelName: 'ESPN' }],
            number_collisions_checked: true,
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      expect(
        await screen.findByText(
          '1 field restored over later changes, 1 not restored, 1 stream list replaced, 1 restored number already in use',
        ),
      ).toBeInTheDocument();
      const results = await screen.findByRole('dialog', { name: 'Rollback Results' });
      expect(within(results).getAllByRole('heading', { level: 3 }).map((h) => h.textContent)).toEqual([
        'Not restored (1)',
        'Restored over a later change (1)',
        'Stream lists replaced (1)',
        'Number already in use (1 channel)',
      ]);
      expect(within(results).getByRole('table', { name: 'Stream lists replaced (1)' })).toHaveTextContent('stream #12');
    });

    it('keeps the fields the rollback overwrote or could not restore on screen until closed', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: true, entities_removed: 0, entities_restored: 1,
            skipped_number_restores: [],
            overwritten_field_changes: [{
              channelId: 3, channelName: 'CNN', field: 'stream_profile_id',
              replacedValue: 9, restoredValue: null, runValue: 3, reason: 'changed_since_run',
            }],
            skipped_field_restores: [{
              channelId: 4, channelName: 'BBC', field: 'epg_data_id',
              previousValue: 1, reason: 'rejected', statusCode: 400,
            }],
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      // The toast is a one-line summary.
      expect(
        await screen.findByText('1 field restored over later changes, 1 not restored'),
      ).toBeInTheDocument();
      // The lists stay in a results dialog until it is closed.
      const results = await screen.findByRole('dialog', { name: 'Rollback Results' });
      const notRestored = within(results).getByRole('table', { name: 'Not restored (1)' });
      expect(notRestored).toHaveTextContent(/BBC/);
      expect(notRestored).toHaveTextContent(/EPG #1/);
      expect(notRestored).toHaveTextContent(/Dispatcharr would not accept this value/);
      expect(notRestored).not.toHaveTextContent(/HTTP/);
      const overwritten = within(results).getByRole('table', { name: 'Restored over a later change (1)' });
      expect(overwritten).toHaveTextContent(/stream profile #9/);
      expect(overwritten).toHaveTextContent(/none/);

      await user.click(within(results).getByRole('button', { name: 'Close' }));
      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Rollback Results' })).toBeNull();
      });
    });

    // Bead wbqlf review W1: a channel number the rollback left as found (it
    // was changed since the run, or could not be read) is shown to the user,
    // not only written to the journal.
    it('names each channel number the rollback left as found', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: true,
            entities_removed: 0,
            entities_restored: 0,
            skipped_number_restores: [
              {
                channelId: 3, channelName: 'CNN', previousNumber: 7,
                baselineNumber: 120, serverNumber: 555, reason: 'changed_since_run',
              },
              {
                channelId: 4, channelName: 'BBC', previousNumber: 8,
                baselineNumber: 121, reason: 'unreadable',
              },
            ],
            journalRowsUnwritten: 0,
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      expect(
        await screen.findByText(/2 channel numbers were left as found/i),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/CNN is now on 555, not 120 as the run left it, so it was not put back to 7/i),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/BBC could not be read, so it was not put back to 8/i),
      ).toBeInTheDocument();
    });

    // Review S2 (wbqlf): a run that merged streams rolls back through the
    // journal unmerge, which restores no numbers; the notice says why.
    it('says a merge rollback restores only the streams', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: true, entities_removed: 0, entities_restored: 1,
            skipped_number_restores: [{
              channelId: 3, channelName: 'CNN', previousNumber: 7,
              baselineNumber: 120, reason: 'not_restored_merge_rollback',
            }],
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      expect(
        await screen.findByText(
          /CNN was not put back to 7, because rolling back a run that merged streams restores only the streams/i,
        ),
      ).toBeInTheDocument();
    });

    // Confirmation review (wbqlf): a restore write that failed is named.
    it('says when the write to put a number back failed', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: true, entities_removed: 0, entities_restored: 0,
            skipped_number_restores: [{
              channelId: 3, channelName: 'CNN', previousNumber: 50,
              baselineNumber: 2001, reason: 'restore_failed',
            }],
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      expect(
        await screen.findByText(
          /The write to put CNN back to 50 failed, so it is still where the run left it \(2001\)/i,
        ),
      ).toBeInTheDocument();
    });

    // Bead hjtln.9: a stream the run removed that the rollback could not put
    // back (deleted from Dispatcharr since the run) is named to the user.
    it('names each removed stream the rollback could not put back', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: true, entities_removed: 0, entities_restored: 1,
            skipped_number_restores: [],
            streams_not_restored: [
              { channelId: 3, channelName: 'CNN', streamId: 30, reason: 'stream_deleted' },
              { channelId: 4, channelName: null, streamId: 41, reason: 'restore_failed' },
            ],
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      expect(
        await screen.findByText(/2 streams the run removed were not put back/i),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/Stream 30 no longer exists in Dispatcharr, so it was not put back on CNN/i),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/Stream 41 could not be written back to Channel 4/i),
      ).toBeInTheDocument();
    });

    // Bead hjtln.17: a rollback whose writes failed is left retryable. The
    // notice says it is incomplete and names everything not reverted.
    it('says an incomplete rollback can be retried and names what was not reverted', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: false, retryable: true,
            error: 'Rollback of execution 1 is incomplete',
            entities_removed: 0, entities_restored: 0,
            skipped_number_restores: [],
            streams_not_restored: [
              { channelId: 3, channelName: 'CNN', streamId: 20, reason: 'restore_failed' },
              { channelId: 3, channelName: 'CNN', streamId: 40, reason: 'remove_failed' },
            ],
            entities_not_reverted: [
              { entityType: 'channel', entityId: 900, entityName: 'New Sports', reason: 'delete_failed' },
            ],
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      const notice = await screen.findByText(
        /Rollback incomplete: some changes could not be reverted, so the run was not marked rolled back\. Run Rollback again to retry\./i,
      );
      expect(notice).toHaveTextContent(/1 stream the run removed was not put back: Stream 20 could not be written back to CNN\./i);
      expect(notice).toHaveTextContent(/1 stream the run added was not taken off: Stream 40 is still on CNN\./i);
      expect(notice).toHaveTextContent(/1 channel or group was not reverted: The channel New Sports could not be deleted\./i);
      expect(screen.queryByText(/^Rolled back\./i)).not.toBeInTheDocument();
    });

    // DI-6 review F-2: a deleted channel or a refused write finishes the
    // rollback and is named with its own reason.
    it('names a deleted channel and a refused write on a finished rollback', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: true, entities_removed: 0, entities_restored: 0,
            skipped_number_restores: [],
            streams_not_restored: [
              { channelId: 3, channelName: 'CNN', streamId: 20, reason: 'channel_deleted', statusCode: 404 },
              { channelId: 4, channelName: 'BBC', streamId: 21, reason: 'rejected', statusCode: 422 },
              { channelId: 4, channelName: 'BBC', streamId: 40, reason: 'remove_rejected', statusCode: 422 },
            ],
            entities_not_reverted: [
              { entityType: 'channel', entityId: 7, entityName: 'Old', reason: 'channel_deleted', statusCode: 404 },
            ],
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      const notice = await screen.findByText(/^Rolled back\. 2 streams the run removed were not put back/i);
      expect(notice).toHaveTextContent(/CNN no longer exists in Dispatcharr, so stream 20 was not put back on it\./i);
      expect(notice).toHaveTextContent(/Dispatcharr refused the write \(HTTP 422\), so stream 21 was not put back on BBC\./i);
      expect(notice).toHaveTextContent(/1 stream the run added was not taken off: Dispatcharr refused the write \(HTTP 422\), so stream 40 is still on BBC\./i);
      expect(notice).toHaveTextContent(/The channel Old no longer exists in Dispatcharr\./i);
    });

    // Bead 3smia: Dispatcharr 0.33+ will not delete a group an M3U account
    // links. The rollback names the group and that reason, not just the status.
    it('names a group an M3U account links and gives the reason', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: true, entities_removed: 0, entities_restored: 0,
            skipped_number_restores: [],
            streams_not_restored: [],
            entities_not_reverted: [
              {
                entityType: 'group', entityId: 77, entityName: 'Sports',
                reason: 'rejected', statusCode: 400, refusal: 'm3u_account_linked',
              },
            ],
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      const notice = await screen.findByText(/1 channel or group was not reverted/i);
      expect(notice).toHaveTextContent(
        /Dispatcharr refused to delete the group Sports because it is linked to an M3U account \(HTTP 400\)\./i,
      );
    });

    it('shows no left-as-found notice when every number was restored', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () =>
          HttpResponse.json({
            success: true, entities_removed: 0, entities_restored: 1,
            skipped_number_restores: [],
          }),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute' }),
      );

      renderWithProviders(<ChannelPipelineTab />);
      await user.click(await screen.findByRole('button', { name: /rollback/i }));
      await waitForRollbackConfirmReady();
      await confirmRollback(user);

      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      });
      expect(screen.queryByText(/left as found/i)).toBeNull();
    });

    it('does not call the rollback API when the confirm dialog is cancelled', async () => {
      const user = userEvent.setup();
      let rollbackCalled = false;
      server.use(
        http.post('/api/channel-pipeline/executions/:id/rollback', () => {
          rollbackCalled = true;
          return HttpResponse.json({ success: true, entities_removed: 0, entities_restored: 0 });
        })
      );

      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute', channels_created: 2 })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await user.click(await screen.findByRole('button', { name: /rollback/i }));

      await waitForRollbackConfirmReady();
      // The dialog explains the legacy-undo mechanism and (h2oxl) that this
      // run has no snapshot, not just a bare confirmation.
      expect(screen.getByText(/legacy per-run undo/i)).toBeInTheDocument();
      // Text spans a <strong> boundary ("no pre-run snapshot"), so match against
      // the dialog's full text content rather than a single node.
      expect(screen.getByRole('dialog', { name: 'Confirm Rollback' }).textContent).toMatch(/no pre-run snapshot/i);

      await user.click(screen.getByRole('button', { name: /cancel/i }));

      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      });

      expect(rollbackCalled).toBe(false);
    });
  });

  describe('snapshot revert affordance (ADR-010 uc51o.7)', () => {
    it('offers snapshot recovery for a failed planned run that has recovery evidence', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'failed', mode: 'execute', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      const recovery = await screen.findByRole('button', { name: /recover from snapshot/i });
      expect(recovery.title).toMatch(/failed run/i);
      expect(screen.getByText(/failed after some changes may have been applied/i)).toBeInTheDocument();
    });

    it('does not offer snapshot recovery for a failed run without evidence', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'failed', mode: 'execute', has_snapshot: false })
      );
      renderWithProviders(<ChannelPipelineTab />);
      await screen.findByTestId('execution-item');
      expect(screen.queryByRole('button', { name: /recover from snapshot/i })).toBeNull();
    });

    it('shows the revert button when has_snapshot is true', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /undo this run/i })).toBeInTheDocument();
      });
    });

    // bead 09x38.9: the "Undo this run" tooltip must state it is a full
    // snapshot restore and contrast with the sibling Rollback action.
    it('gives the "Undo this run" button an explanatory tooltip distinguishing it from Rollback', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      const undoBtn = await screen.findByRole('button', { name: /undo this run/i });
      expect(undoBtn.title).toMatch(/pre-run snapshot/i);
      expect(undoBtn.title).toMatch(/overwriting any changes made since/i);
      expect(undoBtn.title).toMatch(/unlike rollback/i);
    });

    it('hides the revert button when has_snapshot is false', async () => {
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute', has_snapshot: false })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        // Execution item should appear
        expect(screen.getByTestId('execution-item')).toBeInTheDocument();
        // But the revert button must not be rendered
        expect(screen.queryByRole('button', { name: /undo this run/i })).toBeNull();
      });
    });

    it('hides the revert button for dry-run executions even with a snapshot', async () => {
      // dry-run executions never get a snapshot (ADR-010 §D2), so this combo
      // should not arise in production — but the UI must still be safe.
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'dry_run', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.queryByRole('button', { name: /undo this run/i })).toBeNull();
      });
    });

    it('opens the confirm dialog with the overwrite warning when revert is clicked', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /undo this run/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /undo this run/i }));

      await waitFor(() => {
        expect(screen.getByRole('dialog', { name: 'Undo This Run' })).toBeInTheDocument();
        // ADR-010 §D5 mandatory overwrite warning must be visible
        expect(screen.getByTestId('revert-warning')).toBeInTheDocument();
        expect(screen.getByText(/overwrite the current stream assignments/i)).toBeInTheDocument();
        // bead 09x38.9: the confirm copy must contrast with the Rollback action.
        expect(screen.getByText(/unlike rollback, this restores every affected channel/i)).toBeInTheDocument();
      });
    });

    it('does not call the restore API when the confirm dialog is cancelled', async () => {
      const user = userEvent.setup();
      let restoreCalled = false;
      server.use(
        http.post('/api/channel-pipeline/executions/:id/restore-snapshot', () => {
          restoreCalled = true;
          return HttpResponse.json({ success: true, removed_channels: 0, restored_channels: 0, failed_channels: [] });
        })
      );

      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /undo this run/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /undo this run/i }));

      await waitFor(() => {
        expect(screen.getByRole('dialog')).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /cancel/i }));

      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      });

      expect(restoreCalled).toBe(false);
    });

    it('calls restore-snapshot with confirm=true and shows result summary on confirm', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({
          status: 'completed',
          mode: 'execute',
          has_snapshot: true,
          channels_created: 3,
        })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /undo this run/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /undo this run/i }));

      await waitFor(() => {
        expect(screen.getByTestId('revert-confirm-btn')).toBeInTheDocument();
      });

      await user.click(screen.getByTestId('revert-confirm-btn'));

      // After confirm: result summary appears
      await waitFor(() => {
        expect(screen.getByTestId('revert-result-stats')).toBeInTheDocument();
        expect(screen.getByTestId('revert-restored-count')).toBeInTheDocument();
      });
    });

    it('surfaces partial failures in the result summary — never shows as plain success', async () => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/restore-snapshot', () => {
          return HttpResponse.json({
            success: false,
            removed_channels: 2,
            restored_channels: 8,
            failed_channels: [
              { id: 101, name: 'ESPN HD', error: 'Channel not found in Dispatcharr' },
              { id: 102, name: 'CNN', error: 'Stream 9999 no longer exists' },
            ],
          });
        })
      );

      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute', has_snapshot: true })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /undo this run/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /undo this run/i }));
      await waitFor(() => screen.getByTestId('revert-confirm-btn'));
      await user.click(screen.getByTestId('revert-confirm-btn'));

      await waitFor(() => {
        // Partial-failure warning must be present
        expect(screen.getByTestId('revert-partial-failure')).toBeInTheDocument();
        // Failed channels list must appear
        expect(screen.getByTestId('revert-failed-channels')).toBeInTheDocument();
        expect(screen.getByText('ESPN HD')).toBeInTheDocument();
        expect(screen.getByText('CNN')).toBeInTheDocument();
        expect(screen.getByText('Channel not found in Dispatcharr')).toBeInTheDocument();
        // Counts rendered
        expect(screen.getByTestId('revert-restored-count').textContent).toBe('8');
        expect(screen.getByTestId('revert-failed-count').textContent).toBe('2');
      });
    });

    // Bead hjtln.36: a snapshot channel deleted since the run is skipped, not
    // failed. It is named, but the result is not shown as a failure.
    const confirmRevertWith = async (body: Record<string, unknown>) => {
      const user = userEvent.setup();
      server.use(
        http.post('/api/channel-pipeline/executions/:id/restore-snapshot', () =>
          HttpResponse.json(body),
        ),
      );
      mockDataStore.channelPipelineExecutions.push(
        createMockChannelPipelineExecution({ status: 'completed', mode: 'execute', has_snapshot: true })
      );
      renderWithProviders(<ChannelPipelineTab />);
      await waitFor(() => {
        expect(screen.getByRole('button', { name: /undo this run/i })).toBeInTheDocument();
      });
      await user.click(screen.getByRole('button', { name: /undo this run/i }));
      await waitFor(() => screen.getByTestId('revert-confirm-btn'));
      await user.click(screen.getByTestId('revert-confirm-btn'));
      await waitFor(() => screen.getByTestId('revert-result-stats'));
    };

    it('lists a channel deleted since the run as skipped, not as a failure', async () => {
      await confirmRevertWith({
        success: true,
        removed_channels: 0,
        restored_channels: 4,
        skipped_channels: [
          { id: 101, name: 'ESPN HD', reason: 'channel_deleted', statusCode: 404 },
        ],
        failed_channels: [],
      });

      const skipped = screen.getByTestId('revert-skipped-channels');
      expect(within(skipped).getByText(/skipped \(not found in dispatcharr\)/i)).toBeInTheDocument();
      expect(within(skipped).getByText('ESPN HD')).toBeInTheDocument();
      expect(screen.getByTestId('revert-skipped-count').textContent).toBe('1');
      expect(screen.queryByTestId('revert-partial-failure')).not.toBeInTheDocument();
      expect(screen.queryByTestId('revert-failed-channels')).not.toBeInTheDocument();
      expect(screen.queryByTestId('revert-failed-count')).not.toBeInTheDocument();
    });

    it('keeps a deleted channel and a failed channel in separate lists', async () => {
      await confirmRevertWith({
        success: false,
        removed_channels: 0,
        restored_channels: 2,
        skipped_channels: [
          { id: 101, name: 'ESPN HD', reason: 'channel_deleted', statusCode: 404 },
        ],
        failed_channels: [
          { id: 102, name: 'CNN', error: 'Dispatcharr returned an error (HTTP 503).' },
        ],
      });

      const failed = screen.getByTestId('revert-failed-channels');
      const skipped = screen.getByTestId('revert-skipped-channels');
      expect(within(failed).getByText('CNN')).toBeInTheDocument();
      expect(within(failed).queryByText('ESPN HD')).not.toBeInTheDocument();
      expect(within(skipped).getByText('ESPN HD')).toBeInTheDocument();
      expect(within(skipped).queryByText('CNN')).not.toBeInTheDocument();
      expect(screen.getByTestId('revert-partial-failure')).toHaveTextContent(/1 failure\b/);
      expect(screen.getByTestId('revert-failed-count').textContent).toBe('1');
      expect(screen.getByTestId('revert-skipped-count').textContent).toBe('1');
    });

    // Bead ew4p6: a run-created group Dispatcharr will not delete because an
    // M3U account links it is left in place. Named with the reason, but the
    // restore finished, so it is neither a failure nor a retry prompt.
    it('names a group left in place because an M3U account links it', async () => {
      await confirmRevertWith({
        success: true,
        removed_channels: 0,
        restored_channels: 4,
        skipped_channels: [],
        failed_channels: [],
        entities_not_reverted: [
          {
            entityType: 'group', entityId: 77, entityName: 'Sports',
            reason: 'rejected', statusCode: 400, refusal: 'm3u_account_linked',
          },
        ],
      });

      const left = screen.getByTestId('revert-left-in-place');
      expect(within(left).getByText(/left in place/i)).toBeInTheDocument();
      expect(left).toHaveTextContent(
        'Dispatcharr refused to delete the group Sports because it is linked to an M3U account (HTTP 400).',
      );
      expect(screen.getByTestId('revert-left-in-place-count').textContent).toBe('1');
      expect(screen.queryByTestId('revert-partial-failure')).not.toBeInTheDocument();
      expect(screen.queryByTestId('revert-failed-channels')).not.toBeInTheDocument();
    });

    // Bead 9bnrd: any delete Dispatcharr refused for good leaves the entity
    // in place, a channel as well as a group.
    it('names a channel whose delete Dispatcharr refused for good', async () => {
      await confirmRevertWith({
        success: true,
        removed_channels: 0,
        restored_channels: 4,
        skipped_channels: [],
        failed_channels: [],
        entities_not_reverted: [
          {
            entityType: 'channel', entityId: 900, entityName: 'New Sports',
            reason: 'rejected', statusCode: 422,
          },
        ],
      });

      const left = screen.getByTestId('revert-left-in-place');
      expect(left).toHaveTextContent(
        'Dispatcharr refused to delete the channel New Sports (HTTP 422).',
      );
      expect(screen.getByTestId('revert-left-in-place-count').textContent).toBe('1');
      expect(screen.queryByTestId('revert-partial-failure')).not.toBeInTheDocument();
    });

    it('renders a response without skipped_channels from an older server', async () => {
      await confirmRevertWith({
        success: true,
        removed_channels: 1,
        restored_channels: 3,
        failed_channels: [],
      });

      expect(screen.getByTestId('revert-restored-count').textContent).toBe('3');
      expect(screen.queryByTestId('revert-skipped-channels')).not.toBeInTheDocument();
      expect(screen.queryByTestId('revert-dropped-references')).not.toBeInTheDocument();
      expect(screen.queryByTestId('revert-left-in-place')).not.toBeInTheDocument();
    });

    // Bead hjtln.38: a stream, group or EPG entry deleted since the run is
    // left out of its channel's restore. Named, but not shown as a failure.
    it('lists references Dispatcharr no longer has, with what each channel got', async () => {
      await confirmRevertWith({
        success: true,
        removed_channels: 0,
        restored_channels: 2,
        skipped_channels: [],
        dropped_references: [
          { id: 101, name: 'ESPN HD', field: 'streams', referenceId: 30, reason: 'stream_deleted', result: 'removed' },
          { id: 102, name: 'CNN', field: 'channel_group_id', referenceId: 5, reason: 'group_deleted', result: 'kept_current' },
          { id: 102, name: 'CNN', field: 'epg_data_id', referenceId: 9, reason: 'epg_deleted', result: 'set_to_none' },
        ],
        failed_channels: [],
      });

      const dropped = screen.getByTestId('revert-dropped-references');
      expect(within(dropped).getByText(/^no longer in Dispatcharr$/i)).toBeInTheDocument();
      expect(within(dropped).getByText('ESPN HD: stream 30 removed')).toBeInTheDocument();
      expect(within(dropped).getByText('CNN: group 5 kept as current')).toBeInTheDocument();
      expect(within(dropped).getByText('CNN: EPG entry 9 set to none')).toBeInTheDocument();
      expect(screen.getByTestId('revert-dropped-count').textContent).toBe('3');
      expect(screen.queryByTestId('revert-partial-failure')).not.toBeInTheDocument();
      expect(screen.queryByTestId('revert-failed-channels')).not.toBeInTheDocument();
    });

    it('keeps a dropped reference and a failed channel in separate lists', async () => {
      await confirmRevertWith({
        success: false,
        removed_channels: 0,
        restored_channels: 1,
        dropped_references: [
          { id: 101, name: 'ESPN HD', field: 'streams', referenceId: 30, reason: 'stream_deleted', result: 'removed' },
        ],
        failed_channels: [
          { id: 102, name: 'CNN', error: 'Dispatcharr returned an error (HTTP 503).' },
        ],
      });

      const failed = screen.getByTestId('revert-failed-channels');
      const dropped = screen.getByTestId('revert-dropped-references');
      expect(within(failed).getByText('CNN')).toBeInTheDocument();
      expect(within(failed).queryByText(/ESPN HD/)).not.toBeInTheDocument();
      expect(within(dropped).getByText('ESPN HD: stream 30 removed')).toBeInTheDocument();
      expect(within(dropped).queryByText(/CNN/)).not.toBeInTheDocument();
      expect(screen.getByTestId('revert-dropped-count').textContent).toBe('1');
    });
  });

  describe('import/export', () => {
    it('shows import/export buttons', () => {
      renderWithProviders(<ChannelPipelineTab />);

      expect(screen.getByRole('button', { name: /import/i })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /export/i })).toBeInTheDocument();
    });

    it('exports rules as YAML', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'Export Me' })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await user.click(screen.getByRole('button', { name: /export/i }));

      const exportDialog = await screen.findByRole('dialog', { name: 'Export Rules (YAML)' });
      expectDialogLabelledByVisibleHeading(exportDialog, 'Export Rules (YAML)');
      expect(within(exportDialog).getByLabelText(/exported yaml/i)).toBeInTheDocument();
    });

    it('opens import dialog', async () => {
      const user = userEvent.setup();
      renderWithProviders(<ChannelPipelineTab />);

      await user.click(screen.getByRole('button', { name: /import/i }));

      await waitFor(() => {
        expect(screen.getByRole('dialog', { name: 'Import Rules' })).toBeInTheDocument();
        expect(screen.getByLabelText(/yaml content/i)).toBeInTheDocument();
      });
    });

    it('keeps both import and export textareas beneath the Channel Pipeline root', async () => {
      const user = userEvent.setup();
      renderWithProviders(<ChannelPipelineTab />);

      await user.click(screen.getByRole('button', { name: /^import$/i }));
      const importTextarea = await screen.findByLabelText(/yaml content/i);
      expect(importTextarea.closest('.channel-pipeline-tab')).not.toBeNull();

      await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: /close/i }));
      await user.click(screen.getByRole('button', { name: /^export$/i }));
      const exportTextarea = await screen.findByLabelText(/exported yaml/i);
      expect(exportTextarea.closest('.channel-pipeline-tab')).not.toBeNull();
    });

    it('imports rules from YAML', async () => {
      const user = userEvent.setup();
      renderWithProviders(<ChannelPipelineTab />);

      // Open import dialog
      await user.click(screen.getByRole('button', { name: /^import$/i }));

      await waitFor(() => {
        expect(screen.getByLabelText(/yaml content/i)).toBeInTheDocument();
      });

      // Type YAML content into textarea
      const textarea = screen.getByLabelText(/yaml content/i);
      await user.type(textarea, 'rules:');

      // Click the Import button inside the dialog
      const dialog = screen.getByRole('dialog', { name: 'Import Rules' });
      const importButton = within(dialog).getByRole('button', { name: /^import$/i });
      await user.click(importButton);

      await waitFor(() => {
        expect(screen.getByText(/imported rules.*1 created/i)).toBeInTheDocument();
      });
    });
  });

  describe('error handling', () => {
    it('shows error message when fetch fails', async () => {
      server.use(
        http.get('/api/channel-pipeline/rules', () => {
          return new HttpResponse(null, { status: 500 });
        })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText(/failed to load/i)).toBeInTheDocument();
      });
    });

    it('shows retry button on error', async () => {
      server.use(
        http.get('/api/channel-pipeline/rules', () => {
          return new HttpResponse(null, { status: 500 });
        })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument();
      });
    });

    it('shows error toast when run fails', async () => {
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ enabled: true })
      );

      server.use(
        http.post('/api/channel-pipeline/run', () => {
          return new HttpResponse(
            JSON.stringify({ detail: 'Pipeline failed' }),
            { status: 500 }
          );
        })
      );

      const user = userEvent.setup();
      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^run$/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /^run$/i }));

      await waitFor(() => {
        expect(screen.getByText(/pipeline failed/i)).toBeInTheDocument();
      });
    });
  });

  describe('loading states', () => {
    it('shows loading skeleton while fetching rules', async () => {
      renderWithProviders(<ChannelPipelineTab />);

      expect(screen.getByTestId('rules-skeleton')).toBeInTheDocument();

      await waitFor(() => {
        expect(screen.queryByTestId('rules-skeleton')).not.toBeInTheDocument();
      });
    });
  });

  describe('filters and search', () => {
    it('allows filtering rules by enabled status', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'Rule One', enabled: true }),
        createMockChannelPipelineRule({ name: 'Rule Two', enabled: false })
      );

      renderWithProviders(<ChannelPipelineTab />);

      // Both rules should be visible initially
      await waitFor(() => {
        expect(screen.getByText('Rule One')).toBeInTheDocument();
        expect(screen.getByText('Rule Two')).toBeInTheDocument();
      });

      // Filter to enabled only
      await user.click(screen.getByRole('button', { name: /filter/i }));
      await user.click(screen.getByText(/enabled only/i));

      await waitFor(() => {
        expect(screen.getByText('Rule One')).toBeInTheDocument();
        expect(screen.queryByText('Rule Two')).not.toBeInTheDocument();
      });
    });

    it('allows searching rules by name', async () => {
      const user = userEvent.setup();
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'ESPN Rule' }),
        createMockChannelPipelineRule({ name: 'FOX Rule' })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText('ESPN Rule')).toBeInTheDocument();
      });

      await user.type(screen.getByPlaceholderText(/search/i), 'ESPN');

      await waitFor(() => {
        expect(screen.getByText('ESPN Rule')).toBeInTheDocument();
        expect(screen.queryByText('FOX Rule')).not.toBeInTheDocument();
      });
    });
  });

  describe('drag and drop reordering', () => {
    it('allows reordering rules by drag and drop', async () => {
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'First', priority: 1 }),
        createMockChannelPipelineRule({ name: 'Second', priority: 2 }),
        createMockChannelPipelineRule({ name: 'Third', priority: 3 })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText('First')).toBeInTheDocument();
      });

      // Verify drag handles are present
      const dragHandles = screen.getAllByTestId('drag-handle');
      expect(dragHandles).toHaveLength(3);
    });
  });

  /**
   * GH #755 — on an instance with more rules than uvicorn's
   * `--limit-concurrency` (`backend/entrypoint.sh`, default 100), copying a
   * rule fired one `PUT /rules/{id}` per rule at once. Most came back 503, the
   * operator got an error toast, and the copy stayed pinned to the bottom of
   * the list until the page was reloaded.
   *
   * The 120-rule fixture is part of the guard: below the limit the burst never
   * failed, so a small fixture cannot reproduce the reported failure.
   */
  describe('GH #755 rule copy at scale', () => {
    const RULE_COUNT = 120;

    const ruleNamesInOrder = () =>
      screen.getAllByTestId('rule-row').map(row => row.querySelector('.rule-name')?.textContent);

    it('shows the copy directly after the original without a page reload', async () => {
      const user = userEvent.setup();
      const perRuleWrites: string[] = [];
      server.events.on('request:start', ({ request }) => {
        const path = new URL(request.url).pathname;
        if (request.method === 'PUT' && /\/channel-pipeline\/rules\/\d+$/.test(path)) {
          perRuleWrites.push(path);
        }
      });

      for (let i = 0; i < RULE_COUNT; i++) {
        mockDataStore.channelPipelineRules.push(
          createMockChannelPipelineRule({ name: `Bulk Rule ${String(i).padStart(3, '0')}`, priority: i })
        );
      }

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText('Bulk Rule 000')).toBeInTheDocument();
      });

      const originalRow = screen.getAllByTestId('rule-row')[1];
      await user.click(within(originalRow).getByRole('button', { name: /duplicate/i }));

      await waitFor(() => {
        expect(screen.getByText(/Bulk Rule 001 \(Copy\)/)).toBeInTheDocument();
      });

      // The list itself must be right — not just after a refresh.
      const names = ruleNamesInOrder();
      expect(names[names.indexOf('Bulk Rule 001') + 1]).toBe('Bulk Rule 001 (Copy)');
      expect(names[names.length - 1]).not.toBe('Bulk Rule 001 (Copy)');

      // ...and it must not have taken a write per rule to get there.
      expect(perRuleWrites).toHaveLength(0);

      server.events.removeAllListeners('request:start');
    });
  });

  describe('keyboard navigation', () => {
    it('supports keyboard navigation in rules list', async () => {
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ name: 'Rule 1' }),
        createMockChannelPipelineRule({ name: 'Rule 2' })
      );

      renderWithProviders(<ChannelPipelineTab />);

      await waitFor(() => {
        expect(screen.getByText('Rule 1')).toBeInTheDocument();
      });

      // Rule rows should be focusable (tabIndex=0)
      const rows = screen.getAllByTestId('rule-row');
      expect(rows.length).toBe(2);
      expect(rows[0]).toHaveAttribute('tabindex', '0');

      // Focus the first row directly and verify it works
      rows[0].focus();
      expect(document.activeElement).toBe(rows[0]);
    });
  });

  describe('responsive layout', () => {
    it('renders mobile-friendly layout', () => {
      // Mock mobile viewport
      Object.defineProperty(window, 'innerWidth', { value: 375 });
      window.dispatchEvent(new Event('resize'));

      renderWithProviders(<ChannelPipelineTab />);

      expect(screen.getByTestId('channel-pipeline-tab')).toHaveClass('mobile');
    });
  });

  describe('statistics summary', () => {
    it('shows summary statistics', async () => {
      mockDataStore.channelPipelineRules.push(
        createMockChannelPipelineRule({ enabled: true, match_count: 50 }),
        createMockChannelPipelineRule({ enabled: true, match_count: 30 }),
        createMockChannelPipelineRule({ enabled: false, match_count: 20 })
      );

      renderWithProviders(<ChannelPipelineTab />);

      // Statistics are displayed as value and label in separate elements
      await waitFor(() => {
        const statsContainer = document.querySelector('.channel-pipeline-stats');
        expect(statsContainer).toBeInTheDocument();
        // Check that stat values exist within the stats container
        const statValues = statsContainer!.querySelectorAll('.stat-value');
        const values = Array.from(statValues).map(el => el.textContent);
        expect(values).toContain('3');   // 3 rules total
        expect(values).toContain('2');   // 2 enabled
        expect(values).toContain('100'); // 100 total matches
      });
    });
  });
});

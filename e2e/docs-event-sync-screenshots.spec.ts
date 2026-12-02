/**
 * Documentation screenshot capture for docs/event_sync.md (bead qguc7).
 *
 * Regenerates the seven images in docs/images/event_sync/ against the CURRENT
 * UI: 1280x720, dark theme, the left-sidebar shell. It is NOT a regression
 * test and is gated out of normal runs twice over:
 *
 *   1. the test title carries the `[docs:event-sync-screenshots]` tag, so
 *      `--grep docs:event-sync-screenshots` selects it, and
 *   2. it skips itself unless ECM_DOCS_CAPTURE=1, so a plain `playwright test`
 *      (CI, `npm run test:e2e`) reports it as skipped and writes nothing.
 *
 * Run it with `npm run docs:capture:event-sync` (exact build, one worker).
 *
 * Synthetic data only: every API route is mocked, no request leaves the
 * preview server, and any non-local request is aborted. Provider, group and
 * team names are fictional.
 */
import { test, expect, type Page } from '@playwright/test'
import { mkdir } from 'node:fs/promises'
import { resolve } from 'node:path'

const outputDirectory = resolve(process.cwd(), 'docs/images/event_sync')

test.skip(process.env.ECM_DOCS_CAPTURE !== '1', 'Docs screenshot capture: set ECM_DOCS_CAPTURE=1 (see npm run docs:capture:event-sync)')

test.use({
  viewport: { width: 1280, height: 720 },
  colorScheme: 'dark',
  locale: 'en-US',
  timezoneId: 'America/New_York',
})

const EVENT_SYNC_RULE_NAME = 'Live Events (multi-provider)'

const channelGroups = [
  { id: 10, name: 'Example Live Events', channel_count: 6 },
  { id: 11, name: 'Example PPV Events', channel_count: 0 },
  { id: 20, name: 'Sample Network Events', channel_count: 0 },
  { id: 21, name: 'Demo Cable Events', channel_count: 0 },
]

const groupJunctions = [
  { m3u_account_id: 1, m3u_account_name: 'Example Sports', channel_group_id: 10, auto_channel_sync: true, enabled: true, stream_count: 6 },
  { m3u_account_id: 1, m3u_account_name: 'Example Sports', channel_group_id: 11, auto_channel_sync: false, enabled: true, stream_count: 4 },
  { m3u_account_id: 2, m3u_account_name: 'Sample Streams', channel_group_id: 20, auto_channel_sync: false, enabled: true, stream_count: 9 },
  { m3u_account_id: 3, m3u_account_name: 'Demo Cable', channel_group_id: 21, auto_channel_sync: false, enabled: true, stream_count: 5 },
]

const sampleNames = [
  'Sample Network 07 : Riverton Rockets vs. Lakeside Lions @ Jan 17 10:00 AM ET',
  'Sample Network 08 : Harbor City vs. Northgate Knights @ Jan 17 12:30 PM ET',
  'Demo Cable 03: Eastfield Eagles vs. Westbrook Wolves @ 17 Jan 03:00 PM ET',
  'Demo Cable 05: Summit FC vs. Valley United @ 17 Jan 07:00 PM ET',
  'Sample Network 09 : Hilltop Hawks vs. Bayview Bears (1/17 8:15 PM ET)',
  'Sample Network 13 :',
  'Sample Network 14 :',
  'Demo Cable 11 :',
]

function titleOf(name: string): string | null {
  const m = name.match(/^[^:]*\d{2}\s*:\s*(.+?)\s*(?:@|\()/)
  return m ? m[1] : null
}

/** Mock of POST /api/dummy-epg/preview/batch, shaped like the real response. */
function batchPreview(body: { sample_names: string[]; date_pattern?: string }) {
  const datePattern = body.date_pattern ?? ''
  const kind: 'numeric' | 'day-first' | 'month-first' = /P<month>\\d/.test(datePattern)
    ? 'numeric'
    : datePattern.indexOf('P<day>') < datePattern.indexOf('P<month>') ? 'day-first' : 'month-first'
  return body.sample_names.map((name) => {
    const title = titleOf(name)
    const time = name.match(/(\d{1,2}):(\d{2}) (AM|PM)/)
    const dates = {
      'month-first': name.match(/@ ([A-Za-z]{3}) (\d{1,2}) /),
      'day-first': name.match(/@ (\d{1,2}) ([A-Za-z]{3}) /),
      numeric: name.match(/\((\d{1,2})\/(\d{1,2}) /),
    }
    const base = {
      original_name: name, substituted_name: name, substitution_steps: [],
      matched_variant: null, time_variables: null, rendered: null,
    }
    if (!title) {
      return { ...base, matched: true, groups: {}, event_sync_start_valid: false }
    }
    const own = dates[kind]
    if (!own || !time) {
      return { ...base, matched: true, groups: { title }, event_sync_start_valid: false }
    }
    const [month, day] = kind === 'month-first' ? [own[1], own[2]]
      : kind === 'day-first' ? [own[2], own[1]] : [own[1], own[2]]
    return {
      ...base, matched: true, event_sync_start_valid: true,
      groups: { title, day, month, hour: time[1], minute: time[2], ampm: time[3][0].toLowerCase() },
    }
  })
}

function candidate(master: string, score: number, band: 'attach' | 'ambiguous' | 'reject', delta: number, verdict: 'agree' | 'uncertain' | 'conflict' = 'agree', reject: string | null = null) {
  return {
    master_channel_name: master, master_channel_id: 900 + Math.round(score * 100),
    master_parsed_title: master.replace(/^[^:]*:\s*/, ''), master_parsed_start: '2026-01-17T15:00:00Z',
    score, band, team_verdict: verdict, time_delta_minutes: delta, reject_reason: reject, review_status: null,
  }
}

function streamRow(
  id: number, name: string, groupId: number, provider: string, title: string | null,
  start: string | null, disposition: string, extra: Record<string, unknown> = {},
) {
  return {
    stream_id: id, stream_name: name, group_id: groupId, provider, parsed_title: title,
    parsed_start: start, matched_pattern: title ? 'slot-title-month-first-date' : null,
    disposition, unmatchable_reason: null, attach_source: null, would_attach_master: null,
    candidates: [], ...extra,
  }
}

function buildPreview() {
  const m1 = 'Example Live 01: Riverton Rockets vs Lakeside Lions'
  const m2 = 'Example Live 02: Harbor City vs Northgate Knights'
  const m3 = 'Example Live 03: Eastfield Eagles vs Westbrook Wolves'
  const parseFailedNames: Array<[number, string, number, string]> = [
    [201, 'Sample Network 13 :', 20, 'Sample Streams'],
    [202, 'Sample Network 14 :', 20, 'Sample Streams'],
    [203, 'Sample Network 15 :', 20, 'Sample Streams'],
    [204, 'Sample Network 16 :', 20, 'Sample Streams'],
    [211, 'Demo Cable 11 :', 21, 'Demo Cable'],
    [212, 'Demo Cable 12 :', 21, 'Demo Cable'],
    [213, 'Demo Cable 13 :', 21, 'Demo Cable'],
  ]
  const streams = [
    streamRow(101, 'Sample Network 07 : Riverton Rockets vs. Lakeside Lions @ Jan 17 10:00 AM ET', 20, 'Sample Streams',
      'Riverton Rockets vs. Lakeside Lions', '2026-01-17T15:00:00Z', 'would_attach', {
        attach_source: 'threshold', would_attach_master: { channel_id: 901, name: m1 },
        candidates: [candidate(m1, 0.97, 'attach', 0)],
      }),
    streamRow(102, 'Sample Network 08 : Harbor City vs. Northgate Knights @ Jan 17 12:30 PM ET', 20, 'Sample Streams',
      'Harbor City vs. Northgate Knights', '2026-01-17T17:30:00Z', 'would_attach', {
        attach_source: 'threshold', would_attach_master: { channel_id: 902, name: m2 },
        candidates: [candidate(m2, 0.93, 'attach', 5)],
      }),
    streamRow(103, 'Demo Cable 03: Eastfield Eagles vs. Westbrook Wolves @ 17 Jan 03:00 PM ET', 21, 'Demo Cable',
      'Eastfield Eagles vs. Westbrook Wolves', '2026-01-17T20:00:00Z', 'would_attach', {
        attach_source: 'threshold', would_attach_master: { channel_id: 903, name: m3 },
        candidates: [candidate(m3, 0.91, 'attach', 0)],
      }),
    streamRow(104, 'Demo Cable 05: Summit FC vs. Valley United @ 17 Jan 07:00 PM ET', 21, 'Demo Cable',
      'Summit FC vs. Valley United', '2026-01-18T00:00:00Z', 'ambiguous', {
        ambiguous_reason: 'contested_top_candidates',
        candidates: [
          candidate('Example Live 05: Summit FC vs Valley United', 0.86, 'ambiguous', 0, 'agree'),
          candidate('Example Live 06: Summit City vs Valley United', 0.85, 'ambiguous', 0, 'uncertain'),
        ],
      }),
    streamRow(105, 'Sample Network 12 : Pine Ridge Pirates vs. Cedar Park Comets @ Jan 18 01:00 PM ET', 20, 'Sample Streams',
      'Pine Ridge Pirates vs. Cedar Park Comets', '2026-01-18T18:00:00Z', 'unmatched'),
    streamRow(106, 'Demo Cable 09: Coastal Sharks vs. Mountain Bears @ 18 Jan 04:00 PM ET', 21, 'Demo Cable',
      'Coastal Sharks vs. Mountain Bears', '2026-01-18T21:00:00Z', 'unmatched'),
    streamRow(107, 'Demo Cable 10: Lakeside Lions vs. Harbor City @ 19 Jan 08:00 PM ET', 21, 'Demo Cable',
      'Lakeside Lions vs. Harbor City', '2026-01-20T01:00:00Z', 'unmatched'),
    ...parseFailedNames.map(([id, name, gid, provider]) =>
      streamRow(id, name, gid, provider, name.replace(/\s*:\s*$/, ''), null, 'parse_failed', { unmatchable_reason: 'no_parsed_time' })),
  ]
  return {
    preflight: { ok: true, failures: [], warnings: [] },
    summary: {
      secondary_streams: streams.length, would_attach: 3, ambiguous_skipped: 1, unmatched: 3,
      parse_failed: 7, master_channels: 6, master_channels_unparsed: 0,
      would_attach_via_review: 0, candidates_pending_review: 0,
    },
    streams,
    unmatched_streams: [
      { stream_id: 105, stream_name: streams[4].stream_name, group_id: 20, provider: 'Sample Streams',
        parsed_title: 'Pine Ridge Pirates vs. Cedar Park Comets', parsed_start: '2026-01-18T18:00:00Z', best_candidate: null },
      { stream_id: 106, stream_name: streams[5].stream_name, group_id: 21, provider: 'Demo Cable',
        parsed_title: 'Coastal Sharks vs. Mountain Bears', parsed_start: '2026-01-18T21:00:00Z', best_candidate: null },
      { stream_id: 107, stream_name: streams[6].stream_name, group_id: 21, provider: 'Demo Cable',
        parsed_title: 'Lakeside Lions vs. Harbor City', parsed_start: '2026-01-20T01:00:00Z', best_candidate: null },
    ],
    parse_failures: [
      { group_id: 20, group_name: 'Sample Network Events', reason: 'no_parsed_time', count: 4,
        stream_names: parseFailedNames.filter(p => p[2] === 20).map(p => p[1]) },
      { group_id: 21, group_name: 'Demo Cable Events', reason: 'no_parsed_time', count: 3,
        stream_names: parseFailedNames.filter(p => p[2] === 21).map(p => p[1]) },
    ],
    unparsed_master_channels: [],
    truncated: false,
  }
}

function eventSyncRule() {
  return {
    id: 4, name: EVENT_SYNC_RULE_NAME, description: '', enabled: true, priority: 4,
    active_from: null, active_until: null, conditions: [], actions: [],
    run_on_refresh: false, stop_on_first_match: false, sort_order: 'asc',
    orphan_action: 'none', last_run_at: null, match_count: 0,
    created_at: '2026-01-10T12:00:00Z', updated_at: '2026-01-10T12:00:00Z',
    event_sync_config: {
      master: { group_id: 10, m3u_account_id: null },
      secondary: [{ group_id: 20, m3u_account_id: null }, { group_id: 21, m3u_account_id: null }],
      master_group_id: 10, secondary_group_ids: [20, 21], enabled: true,
    },
  }
}

function standardRule(id: number, name: string, description: string, enabled: boolean) {
  return {
    id, name, description, enabled, priority: id, active_from: null, active_until: null,
    conditions: [{ type: 'stream_name_contains', value: 'sports' }],
    actions: [{ type: 'create_channel', name_template: '{stream_name}' }],
    run_on_refresh: false, stop_on_first_match: false, sort_order: 'asc',
    orphan_action: 'delete', last_run_at: null, match_count: 0,
    created_at: '2026-01-10T12:00:00Z', updated_at: '2026-01-10T12:00:00Z', event_sync_config: null,
  }
}

async function installMocks(page: Page, state: { rules: unknown[] }) {
  const json = (body: unknown) => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) })
  // Lowest priority (registered first): anything not matched below is an empty list.
  await page.route('**/api/**', (route) => route.fulfill(json([])))
  const routes: Array<[RegExp, (url: URL, method: string, post: string | null) => unknown]> = [
    [/\/api\/auth\/status/, () => ({ require_auth: false, setup_complete: true, dispatcharr_enabled: false })],
    [/\/api\/auth\/setup-required/, () => ({ required: false })],
    [/\/api\/settings(?:\/|$)/, () => ({
      configured: true, default_channel_profile_ids: [], stream_sort_priority: [], stream_sort_enabled: {},
      m3u_account_priorities: {}, custom_network_prefixes: [], hide_auto_sync_groups: false,
    })],
    [/\/api\/health/, () => ({ status: 'healthy', service: 'ECM', version: '0.0.0', release_channel: 'stable' })],
    [/\/api\/notifications/, () => ({ notifications: [], unread_count: 0, total: 0 })],
    [/\/api\/tasks/, () => ({ tasks: [] })],
    [/\/api\/channel-groups$/, () => channelGroups],
    [/\/api\/providers\/group-settings\/by-provider/, () => groupJunctions],
    [/\/api\/channel-pipeline\/rules/, () => ({ rules: state.rules })],
    [/\/api\/channel-pipeline\/executions/, () => ({ executions: [], total: 0, page: 1, page_size: 25 })],
    [/\/api\/channel-pipeline\/circuit-breaker/, () => ({ disabled: false, reason: null })],
    [/\/api\/channel-pipeline\/event-sync-preview/, () => buildPreview()],
    [/\/api\/profile-conflict-reviews/, () => ({ reviews: [] })],
    [/\/api\/event-sync-reviews/, () => ({ reviews: [], total: 0, page: 1, page_size: 25, total_pages: 0 })],
    [/\/api\/event-sync-exclusions/, () => ({ exclusions: [], total: 0 })],
    [/\/api\/dummy-epg\/preview\/batch/, (_u, _m, post) => batchPreview(JSON.parse(post ?? '{}'))],
  ]
  for (const [pattern, handler] of routes) {
    await page.route(pattern, (route) => {
      const request = route.request()
      return route.fulfill(json(handler(new URL(request.url()), request.method(), request.postData())))
    })
  }
  // Nothing may leave the local preview server.
  await page.route((url) => !['127.0.0.1', 'localhost'].includes(url.hostname), (route) => route.abort())
}

async function settle(page: Page) {
  await page.evaluate(async () => {
    await document.fonts.ready
    await document.fonts.load('24px "Material Icons"', 'check')
  })
  const toasts = page.locator('.toast .toast-dismiss')
  for (let i = 0; i < 5 && await toasts.count() > 0; i += 1) {
    await toasts.evaluateAll((buttons) => buttons.forEach((b) => (b as HTMLElement).click()))
    await page.waitForTimeout(400)
  }
  await page.waitForTimeout(500)
}

async function shot(page: Page, name: string) {
  await settle(page)
  // Current shell: left sidebar with the stacked wordmark, no footer or top nav.
  await expect(page.locator('.primary-sidebar')).toBeVisible()
  await expect(page.locator('footer, .app-footer')).toHaveCount(0)
  await page.screenshot({ path: resolve(outputDirectory, name) })
}

async function toTop(page: Page, selector: string) {
  await page.locator(selector).first().evaluate((el) => el.scrollIntoView({ block: 'start' }))
}

test('[docs:event-sync-screenshots] capture docs/images/event_sync/*.png', async ({ page }) => {
  test.setTimeout(120_000)
  await mkdir(outputDirectory, { recursive: true })
  const state = {
    rules: [
      standardRule(1, 'Sports Channels', 'Creates channels from the Example Sports stream group.', true),
      standardRule(2, 'Movie Channels', '', false),
    ] as unknown[],
  }
  await installMocks(page, state)

  await page.goto('/#channel-pipeline', { waitUntil: 'domcontentloaded' })
  await expect(page.locator('.primary-sidebar')).toBeVisible()
  const close = page.getByRole('button', { name: 'Close' })
  if (await close.isVisible().catch(() => false)) await close.click()
  await page.evaluate(() => document.documentElement.setAttribute('data-theme', 'dark'))
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')

  // 1. Kind chooser.
  await page.getByRole('button', { name: 'Create rule' }).click()
  await expect(page.getByTestId('rule-kind-chooser')).toBeVisible()
  await shot(page, '1-kind-chooser.png')

  // 2. Scope step: a master with auto-sync OFF shows the guidance and Fix.
  await page.getByRole('button', { name: /Event Sync rule/ }).click()
  await expect(page.getByTestId('event-sync-editor')).toBeVisible()
  await page.getByLabel('Rule Name *').fill(EVENT_SYNC_RULE_NAME)
  await page.getByTestId('psg-master-11-any').check()
  await expect(page.locator('.psg-mismatch')).toBeVisible()
  await page.locator('.psg-mismatch').evaluate((el) => el.scrollIntoView({ block: 'center' }))
  await shot(page, '2-editor-master-guidance.png')

  // Switch to the healthy master and pick both secondaries.
  await page.getByTestId('psg-master-10-any').check()
  await page.getByTestId('psg-secondary-20-any').check()
  await page.getByTestId('psg-secondary-21-any').check()
  await expect(page.locator('.psg-mismatch')).toHaveCount(0)

  // 3. Matching step: Test patterns against sample names.
  await page.getByTestId('event-sync-step-2').click()
  await page.getByTestId('event-sync-test-patterns-details').locator('summary').click()
  await page.getByLabel('Sample stream names').fill(sampleNames.join('\n'))
  await page.getByRole('button', { name: 'Test patterns' }).click()
  await expect(page.locator('.test-patterns-table').first()).toBeVisible()
  await page.locator('.test-patterns-table').nth(1).evaluate((el) => el.scrollIntoView({ block: 'start' }))
  await shot(page, '3-test-patterns.png')

  // 4-6. Review step: run the preview.
  await page.getByTestId('event-sync-step-4').click()
  await page.getByRole('button', { name: 'Preview matches' }).click()
  await expect(page.getByTestId('event-sync-summary')).toBeVisible()
  await page.locator('.event-sync-rail-preview').evaluate((el) => el.scrollIntoView({ block: 'start' }))
  await shot(page, '4-preview-summary.png')
  await toTop(page, '[data-testid="event-sync-unmatched"]')
  await shot(page, '5-unmatched-parse-failures.png')
  await toTop(page, '[data-testid="event-sync-parse-failures"]')
  await shot(page, '6-parse-failure-panel.png')

  // 7. Rule list with the saved Event Sync rule (badge, per-rule icons).
  await page.getByRole('button', { name: 'Cancel', exact: true }).click()
  await page.getByTestId('event-sync-discard-confirm').click()
  await expect(page.getByTestId('event-sync-editor')).toHaveCount(0)
  state.rules.push(eventSyncRule())
  await page.reload({ waitUntil: 'domcontentloaded' })
  await expect(page.getByText(EVENT_SYNC_RULE_NAME)).toBeVisible()
  await expect(page.locator('.rule-kind-badge')).toHaveText('Event Sync')
  await page.getByText(EVENT_SYNC_RULE_NAME).evaluate((el) => el.scrollIntoView({ block: 'center' }))
  await shot(page, '7-rule-list-badge.png')
})

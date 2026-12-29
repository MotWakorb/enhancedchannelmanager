/**
 * Documentation screenshot capture for docs/normalization.md (bead gk4d0).
 *
 * Regenerates the two images in docs/images/normalization/ against the CURRENT
 * UI: dark theme, the left-sidebar shell (Settings -> Channel Normalization).
 * It is NOT a regression test and is gated out of normal runs twice over:
 *
 *   1. every test title carries the `[docs:normalization-screenshots]` tag, so
 *      `--grep docs:normalization-screenshots` selects them, and
 *   2. the file skips itself unless ECM_DOCS_CAPTURE=1, so a plain
 *      `playwright test` (CI, `npm run test:e2e`) reports it as skipped and
 *      writes nothing.
 *
 * Run it with `npm run docs:capture:normalization` (exact build, one worker).
 *
 * Synthetic data only: every API route is mocked (see fixtures/docs-capture.ts),
 * no request leaves the preview server, and channel and rule names are
 * fictional.
 */
import { test, expect, type Page } from '@playwright/test'
import {
  authRoutes, baseRoutes, docsOutputDirectory, installMocks, openApp, shot, type JsonHandler,
} from './fixtures/docs-capture'

const out = docsOutputDirectory('docs/images/normalization')

test.skip(process.env.ECM_DOCS_CAPTURE !== '1', 'Docs screenshot capture: set ECM_DOCS_CAPTURE=1 (see npm run docs:capture:normalization)')

test.use({
  // 1440x900 like the images this replaces: the rule trace needs the extra room.
  viewport: { width: 1440, height: 900 },
  colorScheme: 'dark',
  locale: 'en-US',
  timezoneId: 'America/New_York',
})

const NOW = '2026-01-17T15:00:00Z'

type Obj = Record<string, unknown>

function rule(id: number, groupId: number, name: string, extra: Obj = {}) {
  return {
    id, group_id: groupId, name, description: null, enabled: true, priority: id,
    condition_type: 'regex', condition_value: '', case_sensitive: false, tag_group_id: null,
    tag_match_position: null, require_delimiter: false, tag_group_name: null, conditions: null,
    condition_logic: 'AND', action_type: 'regex_replace', action_value: '', else_action_type: null,
    else_action_value: null, stop_processing: false, is_builtin: false, created_at: NOW,
    updated_at: NOW, ...extra,
  }
}

function group(id: number, name: string, description: string, rules: Obj[]) {
  return {
    id, name, description, enabled: true, priority: id, is_builtin: false,
    created_at: NOW, updated_at: NOW, rules,
  }
}

const ruleGroups = [
  group(1, 'Country Prefixes', 'Strip provider country prefixes from stream names.', [
    rule(11, 1, 'Strip country prefix', { condition_value: '^(US|UK|CA)\\s*\\|\\s*', action_value: '' }),
  ]),
  group(2, 'Quality Tags', 'Remove resolution and quality suffixes.', [
    rule(21, 2, 'Strip HD suffix', { condition_type: 'ends_with', condition_value: ' HD', action_type: 'strip_suffix', action_value: ' HD' }),
    rule(22, 2, 'Strip FHD suffix', { condition_type: 'ends_with', condition_value: ' FHD', action_type: 'strip_suffix', action_value: ' FHD' }),
  ]),
  group(3, 'Event Passes', 'Drop trailing time-zone tags on event passes.', [
    rule(31, 3, 'Strip time-zone tag', { condition_value: '\\s*\\|\\s*(CT|ET|PT)$', action_value: '' }),
  ]),
  group(4, 'Capitalization', 'Tidy up casing.', [
    rule(41, 4, 'Title-case names', { condition_type: 'always', action_type: 'capitalize' }),
  ]),
]

const sampleInputs = [
  'US| Example Sports HD',
  'UK| Sample Drama FHD',
  'US| Demo League Pass | CT',
  'US| sample news channel',
]

const testResults = [
  { original: 'US| Example Sports HD', normalized: 'Example Sports', changed: true, rules_applied: [11, 21], transformations: [
    { rule_id: 11, before: 'US| Example Sports HD', after: 'Example Sports HD' },
    { rule_id: 21, before: 'Example Sports HD', after: 'Example Sports' },
  ] },
  { original: 'UK| Sample Drama FHD', normalized: 'Sample Drama', changed: true, rules_applied: [11, 22], transformations: [
    { rule_id: 11, before: 'UK| Sample Drama FHD', after: 'Sample Drama FHD' },
    { rule_id: 22, before: 'Sample Drama FHD', after: 'Sample Drama' },
  ] },
  { original: 'US| Demo League Pass | CT', normalized: 'Demo League Pass', changed: true, rules_applied: [11, 31], transformations: [
    { rule_id: 11, before: 'US| Demo League Pass | CT', after: 'Demo League Pass | CT' },
    { rule_id: 31, before: 'Demo League Pass | CT', after: 'Demo League Pass' },
  ] },
  { original: 'US| sample news channel', normalized: 'Sample News Channel', changed: true, rules_applied: [11, 41], transformations: [
    { rule_id: 11, before: 'US| sample news channel', after: 'sample news channel' },
    { rule_id: 41, before: 'sample news channel', after: 'Sample News Channel' },
  ] },
]

function diffRow(
  id: number, current: string, proposed: string, groupName: string,
  transformations: Array<{ rule_id: number; before: string; after: string }>, extra: Obj = {},
) {
  return {
    channel_id: id, current_name: current, proposed_name: proposed, normalized_core: proposed,
    channel_number_prefix: '', group_id: 7, group_name: groupName, collision: false,
    collision_target_id: null, collision_target_name: null, collision_target_group_id: null,
    collision_target_group_name: null, suggested_action: 'rename', transformations, ...extra,
  }
}

const dryRunDiffs = [
  diffRow(101, 'US| Example Sports HD', 'Example Sports', 'Example Sports', [
    { rule_id: 11, before: 'US| Example Sports HD', after: 'Example Sports HD' },
    { rule_id: 21, before: 'Example Sports HD', after: 'Example Sports' },
  ]),
  diffRow(102, 'UK| Sample Drama FHD', 'Sample Drama', 'Example Entertainment', [
    { rule_id: 11, before: 'UK| Sample Drama FHD', after: 'Sample Drama FHD' },
    { rule_id: 22, before: 'Sample Drama FHD', after: 'Sample Drama' },
  ]),
  diffRow(103, 'US| Demo League Pass | CT', 'Demo League Pass', 'Example Sports', [
    { rule_id: 11, before: 'US| Demo League Pass | CT', after: 'Demo League Pass | CT' },
    { rule_id: 31, before: 'Demo League Pass | CT', after: 'Demo League Pass' },
  ]),
  diffRow(104, 'US| sample news channel', 'Sample News Channel', 'Example News', [
    { rule_id: 11, before: 'US| sample news channel', after: 'sample news channel' },
    { rule_id: 41, before: 'sample news channel', after: 'Sample News Channel' },
  ]),
  diffRow(105, 'US| Example Sports 2 HD', 'Example Sports 2', 'Example Sports', [
    { rule_id: 11, before: 'US| Example Sports 2 HD', after: 'Example Sports 2 HD' },
    { rule_id: 21, before: 'Example Sports 2 HD', after: 'Example Sports 2' },
  ]),
  diffRow(106, 'CA| Demo Weather HD', 'Demo Weather', 'Example News', [
    { rule_id: 11, before: 'CA| Demo Weather HD', after: 'Demo Weather HD' },
    { rule_id: 21, before: 'Demo Weather HD', after: 'Demo Weather' },
  ]),
]

function routes(): Array<[RegExp, JsonHandler]> {
  return [
    [/\/api\/settings(?:\/|\?|$)/, () => ({
      configured: true, url: 'http://dispatcharr.example.invalid:9191', auth_method: 'password',
      username: 'ecm-service', theme: 'dark', date_format: 'auto', default_channel_profile_ids: [],
      linked_m3u_accounts: [], stream_sort_priority: [], stream_sort_enabled: {},
      m3u_account_priorities: {}, custom_network_prefixes: [], hide_auto_sync_groups: false,
    })],
    [/\/api\/providers$/, () => []],
    [/\/api\/channel-groups(?:\?|$)/, () => []],
    [/\/api\/tags\/groups/, () => ({ groups: [] })],
    [/\/api\/normalization\/mappings$/, () => ({ mappings: [] })],
    [/\/api\/normalization\/rules/, () => ({ groups: ruleGroups })],
    [/\/api\/normalization\/test-batch$/, () => ({ results: testResults })],
    [/\/api\/normalization\/apply-to-channels/, () => ({
      dry_run: true, diffs: dryRunDiffs, channels_with_changes: dryRunDiffs.length,
    })],
  ]
}

async function start(page: Page) {
  await installMocks(page, [...baseRoutes, ...authRoutes.signedIn, ...routes()])
  await openApp(page, '#settings/normalization')
  await expect(page.getByRole('heading', { name: 'Normalization Rules Engine' })).toBeVisible()
}

test('[docs:normalization-screenshots] Test Rules panel with results', async ({ page }) => {
  test.setTimeout(120_000)
  await start(page)

  await page.locator('.norm-engine-test-header').click()
  await page.locator('.norm-engine-test-input textarea').fill(sampleInputs.join('\n'))
  await page.getByRole('button', { name: 'Run Test' }).click()
  await expect(page.locator('.norm-engine-test-result')).toHaveCount(sampleInputs.length)
  // Scroll only the Settings content pane (scrollIntoView would also shift the
  // whole document and clip the sidebar).
  await page.getByRole('heading', { name: 'Normalization Rules Engine' }).evaluate((heading) => {
    let pane: HTMLElement | null = heading.parentElement
    while (pane && !/(auto|scroll)/.test(getComputedStyle(pane).overflowY)) pane = pane.parentElement
    if (!pane) return
    pane.scrollTop += heading.getBoundingClientRect().top - pane.getBoundingClientRect().top - 24
  })
  await shot(page, out, 'normalization-test-rules.png')
})

test('[docs:normalization-screenshots] Apply to existing channels dry run', async ({ page }) => {
  test.setTimeout(120_000)
  await start(page)

  await page.getByTestId('apply-to-channels-btn').click()
  const modal = page.getByRole('dialog')
  await expect(modal).toBeVisible()
  await expect(modal.getByText('6 channels with changes')).toBeVisible()
  // Expand the first row's rule-trace drawer.
  await modal.locator('tbody tr').first().locator('button[aria-expanded]').click()
  await expect(modal.getByText(/Rules fired for/)).toBeVisible()
  await shot(page, out, 'apply-to-channels-dry-run.png')
})

/**
 * Documentation screenshot capture for the Getting Started guide
 * (docs/user_guide/getting-started/*.md), bead gk4d0.
 *
 * Regenerates the sixteen images in docs/images/user_guide/getting-started/
 * against the CURRENT UI: 1280x720, dark theme, the left-sidebar shell. It is
 * NOT a regression test and is gated out of normal runs twice over:
 *
 *   1. every test title carries the `[docs:getting-started-screenshots]` tag, so
 *      `--grep docs:getting-started-screenshots` selects them, and
 *   2. the file skips itself unless ECM_DOCS_CAPTURE=1, so a plain
 *      `playwright test` (CI, `npm run test:e2e`) reports it as skipped and
 *      writes nothing.
 *
 * Run it with `npm run docs:capture:getting-started` (exact build, one worker).
 *
 * Synthetic data only: every API route is mocked (see fixtures/docs-capture.ts),
 * no request leaves the preview server, and provider, group, channel and
 * stream names are fictional.
 */
import { test, expect, type Page } from '@playwright/test'
import { mkdir } from 'node:fs/promises'
import { resolve } from 'node:path'
import {
  CAPTURE_VIEWPORT, authRoutes, baseRoutes, docsOutputDirectory, installMocks, openApp,
  settle, shot, shotElement, type JsonHandler,
} from './fixtures/docs-capture'

const out = docsOutputDirectory('docs/images/user_guide/getting-started')

test.skip(process.env.ECM_DOCS_CAPTURE !== '1', 'Docs screenshot capture: set ECM_DOCS_CAPTURE=1 (see npm run docs:capture:getting-started)')

test.use({
  viewport: CAPTURE_VIEWPORT,
  colorScheme: 'dark',
  locale: 'en-US',
  timezoneId: 'America/New_York',
})

const NOW = '2026-01-17T15:00:00Z'
const NEW_ACCOUNT_NAME = 'Example Sports M3U'

type Obj = Record<string, unknown>

function account(id: number, name: string, extra: Obj = {}) {
  return {
    id, name, server_url: `http://provider-${id}.example.invalid/playlist.m3u`, file_path: null,
    server_group: null, max_streams: 0, is_active: true, created_at: NOW, updated_at: NOW,
    user_agent: null, profiles: [], locked: false, channel_groups: [], refresh_interval: 24,
    custom_properties: null, account_type: 'STD', username: null, password: null,
    stale_stream_days: 7, priority: 0, status: 'success', last_message: null, enable_vod: false,
    auto_enable_new_groups_live: true, auto_enable_new_groups_vod: false,
    auto_enable_new_groups_series: false, ...extra,
  }
}

function junction(id: number, groupId: number, name: string, enabled: boolean) {
  return {
    id, channel_group: groupId, channel_group_name: name, enabled, enabled_vod: false,
    enabled_series: false, auto_channel_sync: false, auto_sync_channel_start: null,
    custom_properties: null,
  }
}

function epgSource(id: number, name: string, count: number, extra: Obj = {}) {
  return {
    id, name, source_type: 'xmltv', url: `http://guide-${id}.example.invalid/guide.xml.gz`,
    api_key: null, username: null, is_active: true, file_path: null, refresh_interval: 24,
    priority: 0, status: 'success', last_message: null, created_at: NOW, updated_at: NOW,
    custom_properties: null, epg_data_count: String(count), ...extra,
  }
}

function buildState() {
  return {
    accounts: [
      account(1, 'Sample Streams', { account_type: 'XC', username: 'sample', channel_groups: [
        junction(11, 101, 'Sample News', true), junction(12, 102, 'Sample Movies', true),
      ] }),
      account(2, 'Demo Cable Lineup', { channel_groups: [
        junction(21, 103, 'Demo Cable Basic', true), junction(22, 104, 'Demo Cable Premium', true),
        junction(23, 105, 'Demo Cable PPV', true),
      ] }),
    ] as Obj[],
    epgSources: [
      epgSource(1, 'Sample Guide Data', 1240),
      epgSource(2, 'Demo Network Guide', 386),
    ] as Obj[],
  }
}

type State = ReturnType<typeof buildState>

function managerRoutes(state: State): Array<[RegExp, JsonHandler]> {
  return [
    [/\/api\/settings(?:\/|\?|$)/, () => ({
      configured: true, url: 'http://dispatcharr.example.invalid:9191', username: 'ecm-service',
      auth_method: 'password', default_channel_profile_ids: [], stream_sort_priority: [],
      stream_sort_enabled: {}, m3u_account_priorities: {}, custom_network_prefixes: [],
      hide_auto_sync_groups: false, theme: 'dark',
    })],
    [/\/api\/providers$/, () => state.accounts],
    [/\/api\/providers\/catchup-status/, () => ({})],
    [/\/api\/providers\/group-settings/, () => ({})],
    [/\/api\/m3u\/server-groups/, () => []],
    [/\/api\/channel-groups$/, () => state.accounts.flatMap((a) => (a.channel_groups as Obj[]).map((g) => ({
      id: g.channel_group, name: g.channel_group_name,
    })))],
    [/\/api\/m3u\/accounts\/(\d+)$/, (url, method, post) => {
      const id = Number(url.pathname.split('/').at(-1))
      const found = state.accounts.find((a) => a.id === id)
      if (method === 'PATCH' || method === 'PUT') return { ...found, ...JSON.parse(post ?? '{}') }
      return found
    }],
    [/\/api\/m3u\/accounts\/(\d+)\/group-settings$/, (url, _method, post) => {
      const id = Number(url.pathname.split('/').at(-2))
      const found = state.accounts.find((a) => a.id === id)
      const settings = (JSON.parse(post ?? '{}') as { group_settings?: Array<{ channel_group: number; enabled: boolean }> })
        .group_settings ?? []
      for (const g of (found?.channel_groups ?? []) as Obj[]) {
        const next = settings.find((s) => s.channel_group === g.channel_group)
        if (next) g.enabled = next.enabled
      }
      // Save & Refresh: the account row then shows a fresh Last Updated stamp.
      if (found) {
        found.updated_at = '2026-01-17T15:42:00Z'
        found.last_message = 'Processing completed in 2.4 seconds. Streams: 0 created, 0 updated, 0 marked stale, 0 removed. Total processed: 430.'
      }
      return { status: 'ok', ecm_profile_apply: [] }
    }],
    // The refresh itself changes nothing here: the app also fires one right
    // after account creation, which must not move the "created" screenshot on.
    [/\/api\/m3u\/refresh\/(\d+)$/, () => ({ success: true, message: 'Refresh started' })],
    [/\/api\/m3u\/accounts$/, (_u, method, post) => {
      if (method !== 'POST') return state.accounts
      const body = JSON.parse(post ?? '{}') as Obj
      const created = account(3, String(body.name), {
        server_url: body.server_url, status: 'success', channel_groups: [
          junction(31, 111, 'Example Sports', true), junction(32, 112, 'Example News', true),
          junction(33, 113, 'Default Group', true),
        ],
      })
      state.accounts.push(created)
      return created
    }],
    [/\/api\/epg\/sources$/, (_u, method, post) => {
      if (method !== 'POST') return state.epgSources
      const body = JSON.parse(post ?? '{}') as Obj
      const created = epgSource(3, String(body.name), 214, { url: body.url })
      state.epgSources.push(created)
      return created
    }],
    [/\/api\/epg\/data/, () => []],
  ]
}

async function start(page: Page, routes: Array<[RegExp, JsonHandler]>, hash: string, signedIn = true) {
  await installMocks(page, [...baseRoutes, ...(signedIn ? authRoutes.signedIn : authRoutes.signedOut), ...routes])
  await openApp(page, hash)
}

test('[docs:getting-started-screenshots] M3U Manager: add account, created, groups, refresh', async ({ page }) => {
  test.setTimeout(120_000)
  const state = buildState()
  await start(page, managerRoutes(state), '#m3u-manager')

  // 1. Add M3U Account modal, filled in.
  await page.getByRole('button', { name: 'Add M3U Account' }).click()
  const modal = page.getByRole('dialog')
  await expect(modal).toBeVisible()
  await modal.getByLabel('Account Name').fill(NEW_ACCOUNT_NAME)
  await modal.getByLabel('M3U URL').fill('http://provider.example.invalid/sports/playlist.m3u')
  await shot(page, out, '1-add-m3u-account.png')

  // 2. The new account in the M3U Accounts table.
  await modal.getByRole('button', { name: 'Create Account' }).click()
  await expect(modal).toHaveCount(0)
  await expect(page.getByText(NEW_ACCOUNT_NAME)).toBeVisible()
  await shot(page, out, '2-m3u-account-created.png')

  // 5. Manage Groups modal: toggle one group off.
  const row = page.locator('.m3u-account-row', { hasText: NEW_ACCOUNT_NAME })
  await row.getByRole('button', { name: `More actions for ${NEW_ACCOUNT_NAME}` }).click()
  await page.getByText('Manage Groups', { exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Manage Groups' })).toBeVisible()
  const groupRow = page.locator('.group-row', { hasText: 'Default Group' })
  await groupRow.locator('.group-enabled label.toggle').click()
  await expect(page.getByText('2 / 3 enabled')).toBeVisible()
  await shot(page, out, '5-select-groups.png')

  // 6. After Save & Refresh the row shows the reduced group count and a fresh
  // Last Updated stamp.
  await page.getByRole('button', { name: 'Save & Refresh' }).click()
  await expect(page.getByRole('heading', { name: 'Manage Groups' })).toHaveCount(0)
  await expect(row.getByText('2 / 3 groups')).toBeVisible()
  await page.mouse.move(0, 0)
  await shot(page, out, '6-refresh-m3u.png')
})

test('[docs:getting-started-screenshots] EPG Manager: add source, created', async ({ page }) => {
  test.setTimeout(120_000)
  const state = buildState()
  await start(page, managerRoutes(state), '#epg-manager')

  // 3. Add Standard EPG modal, filled in.
  await page.getByRole('button', { name: 'Add Standard EPG' }).first().click()
  const modal = page.getByRole('dialog')
  await expect(modal).toBeVisible()
  await modal.getByLabel('Name').fill('Example Guide Data')
  await modal.getByLabel('XMLTV URL').fill('http://guide.example.invalid/example-guide.xml.gz')
  await shot(page, out, '3-add-epg-source.png')

  // 4. The new source in the EPG Sources table.
  await modal.getByRole('button', { name: 'Add EPG' }).click()
  await expect(modal).toHaveCount(0)
  await expect(page.getByText('Example Guide Data')).toBeVisible()
  await shot(page, out, '4-epg-source-created.png')
})

const STREAM_GROUP = 'Example Sports Streams'

function channelRoutes(): Array<[RegExp, JsonHandler]> {
  const streams = [1, 2, 3, 4].map((n) => ({
    id: 600 + n, name: `Example Sports ${n}`, url: `http://provider.example.invalid/stream/sports-${n}.ts`,
    m3u_account: 3, logo_url: null, tvg_id: null, channel_group: 111, channel_group_name: STREAM_GROUP,
    is_custom: false,
  }))
  const channels = [{
    id: 1, channel_number: 1, name: 'Sample Network One', channel_group_id: 7, tvg_id: null,
    tvc_guide_stationid: null, epg_data_id: null, streams: [], stream_profile_id: null, uuid: 'sample-1',
    logo_id: null, auto_created: false, auto_created_by: null, auto_created_by_name: null,
  }]
  const page = (results: unknown[]) => ({ count: results.length, next: null, previous: null, results })
  return [
    [/\/api\/settings(?:\/|\?|$)/, () => ({
      configured: true, default_channel_profile_ids: [], stream_sort_priority: [],
      stream_sort_enabled: {}, m3u_account_priorities: {}, custom_network_prefixes: [],
      hide_auto_sync_groups: false, theme: 'dark',
    })],
    [/\/api\/providers$/, () => [account(3, NEW_ACCOUNT_NAME)]],
    [/\/api\/channel-groups(?:\?|$)/, () => [{ id: 7, name: 'Sample Network' }]],
    [/\/api\/channels(?:\?|$)/, () => page(channels)],
    [/\/api\/channels\/\d+\/streams/, () => []],
    [/\/api\/stream-groups/, () => [{ name: STREAM_GROUP, count: streams.length }]],
    [/\/api\/streams(?:\?|$)/, () => page(streams)],
    [/\/api\/streams\/stale-ids/, () => ({ stale_stream_ids: [], last_seen: {} })],
    [/\/api\/normalization\/mappings\/resolve$/, (_u, _m, post) => ({
      results: ((JSON.parse(post ?? '{}') as { texts?: string[] }).texts ?? [])
        .map((text) => ({ original: text, preferred_name: null })),
    })],
    [/\/api\/normalization\/normalize$/, (_u, _m, post) => ({
      results: ((JSON.parse(post ?? '{}') as { texts?: string[] }).texts ?? [])
        .map((text) => ({ original: text, normalized: text, changed: false, rules_applied: [], transformations: [] })),
    })],
    [/\/api\/stream-stats\/by-ids/, () => ({})],
    [/\/api\/channels\/logos/, () => page([])],
    [/\/api\/epg\/sources/, () => []],
    [/\/api\/epg\/data/, () => []],
  ]
}

test('[docs:getting-started-screenshots] Channel Manager: edit mode, groups, channels, streams, apply', async ({ page }) => {
  test.setTimeout(120_000)
  await start(page, channelRoutes(), '#channel-manager')

  // 7. Edit Mode just enabled.
  await page.getByRole('button', { name: /Edit Mode/ }).click()
  await expect(page.getByRole('button', { name: /Create new channel group/ })).toBeVisible()
  await shot(page, out, '7-edit-mode-on.png')

  // 9. Create New Channel Group: type a name, then create it (twice).
  await page.getByRole('button', { name: /Create new channel group/ }).click()
  const groupModal = page.locator('.modal-content', { hasText: 'Create New Channel Group' })
  await groupModal.getByPlaceholder('e.g., Sports, Movies, News').fill('Example Sports')
  await shot(page, out, '9-create-channel-group-modal.png')
  await groupModal.getByRole('button', { name: 'Create Group' }).click()
  await expect(groupModal).toHaveCount(0)
  await page.getByRole('button', { name: /Create new channel group/ }).click()
  await groupModal.getByPlaceholder('e.g., Sports, Movies, News').fill('Example News')
  await groupModal.getByRole('button', { name: 'Create Group' }).click()
  await expect(groupModal).toHaveCount(0)

  // 8. Create Channel dialog with an existing group selected.
  await page.getByRole('button', { name: /Create new channel$/ }).click()
  const channelDialog = page.getByRole('dialog')
  await expect(channelDialog).toBeVisible()
  await channelDialog.getByPlaceholder('Enter channel name').fill('Example Sports One')
  await channelDialog.getByPlaceholder('e.g., 100 or 38.1').fill('100')
  await channelDialog.getByText('Channel Group', { exact: true }).click()
  const pickGroup = async (group: string) => {
    // Bring the select to the top of the dialog so its menu opens fully visible.
    await channelDialog.getByText('-- Select a group --').evaluate((el) => el.scrollIntoView({ block: 'start' }))
    await channelDialog.getByText('-- Select a group --').click()
    await page.getByPlaceholder('Search groups...').fill(group)
    // The menu is portalled to the end of <body>, so its option is the last match.
    await page.getByText(group, { exact: true }).last().click()
    await expect(page.getByPlaceholder('Search groups...')).toHaveCount(0)
  }
  await pickGroup('Example Sports')
  await channelDialog.locator('.channel-group-section, .modal-body').first().evaluate((el) => { el.scrollTop = el.scrollHeight }).catch(() => undefined)
  await shot(page, out, '8-create-channel.png')
  await channelDialog.getByRole('button', { name: 'Create Channel' }).click()
  await expect(channelDialog).toHaveCount(0)

  const addChannel = async (name: string, number: string, group: string) => {
    await page.getByRole('button', { name: /Create new channel$/ }).click()
    await expect(channelDialog).toBeVisible()
    await channelDialog.getByPlaceholder('Enter channel name').fill(name)
    await channelDialog.getByPlaceholder('e.g., 100 or 38.1').fill(number)
    await channelDialog.getByText('Channel Group', { exact: true }).click()
    await pickGroup(group)
    await channelDialog.getByRole('button', { name: 'Create Channel' }).click()
    await expect(channelDialog).toHaveCount(0)
  }
  await addChannel('Example Sports Two', '101', 'Example Sports')
  await addChannel('Example News One', '200', 'Example News')

  // 10. Both new groups, expanded to show the channels assigned to them.
  await page.getByRole('region', { name: 'Channels' }).getByRole('button', { name: 'Expand all groups' }).click()
  await expect(page.getByText('Example Sports Two')).toBeVisible()
  await page.locator('.group-toggle-btn', { hasText: 'Sample Network' }).click()
  await expect(page.getByText('Sample Network One')).toHaveCount(0)
  await page.mouse.move(1000, 600)
  await shot(page, out, '10-channel-groups-created.png')

  // 11. Attach a stream: expand the provider's stream group, select the target
  // channel (which opens its stream drop zone), then drag a stream onto it.
  const streamsRegion = page.getByRole('region', { name: 'Streams' })
  await streamsRegion.getByText('Other', { exact: true }).click()
  await streamsRegion.getByText(STREAM_GROUP).click()
  await expect(streamsRegion.getByText('Example Sports 2')).toBeVisible()
  await page.getByTitle('Click to expand/collapse').nth(1).click()
  const dropZone = page.locator('.inline-streams').first()
  await expect(dropZone).toBeVisible()
  await streamsRegion.getByRole('button', { name: 'Drag inventory stream Example Sports 2 to assign it to a channel' }).dragTo(dropZone)
  await expect(page.locator('.inline-streams').getByText('Example Sports 2')).toBeVisible()
  // Hover the assigned stream so its play / preview / remove controls show.
  await page.locator('.inline-streams').getByText('Example Sports 2').hover()
  await shot(page, out, '11-add-streams-to-channels.png')

  // 12. Done opens the Exit Edit Mode summary: Keep Editing, Discard, Apply All.
  await page.locator('button', { hasText: 'Done' }).first().click()
  await expect(page.getByText('Exit Edit Mode', { exact: true }).first()).toBeVisible()
  await expect(page.getByText('Apply All', { exact: true })).toBeVisible()
  await shot(page, out, '12-exit-edit-mode-apply.png')
})

function settingsRoutes(): Array<[RegExp, JsonHandler]> {
  return [
    [/\/api\/settings(?:\/|\?|$)/, () => ({
      configured: true, url: 'http://dispatcharr.example.invalid:9191', auth_method: 'password',
      username: 'ecm-service', dispatcharr_api_key_configured: false, api_key_configured: false,
      auto_rename_channel_number: false, include_channel_number_in_name: false,
      channel_number_separator: ' | ', remove_country_prefix: false, include_country_in_name: false,
      country_separator: '|', timezone_preference: 'both', show_stream_urls: true,
      hide_auto_sync_groups: false, hide_ungrouped_streams: false, hide_epg_urls: false,
      hide_m3u_urls: false, gracenote_conflict_mode: 'ask', theme: 'dark', date_format: 'auto',
      default_channel_profile_ids: [], linked_m3u_accounts: [], allow_multi_provider_auto_sync: false,
      epg_auto_match_threshold: 80, stream_sort_priority: [], stream_sort_enabled: {},
      m3u_account_priorities: {}, custom_network_prefixes: [], ssrf_outbound_mode: 'lan_friendly',
    })],
    [/\/api\/providers$/, () => []],
    [/\/api\/channel-groups(?:\?|$)/, () => []],
    [/\/api\/backup\/saved/, () => []],
    [/\/api\/backup\/export-sections/, () => [
      { key: 'settings', label: 'Settings' }, { key: 'channel_pipeline', label: 'Channel Pipeline rules' },
    ]],
  ]
}

test('[docs:getting-started-screenshots] Settings: connection card and modal, outbound policy card', async ({ page }) => {
  test.setTimeout(120_000)
  await start(page, settingsRoutes(), '#settings/general')

  // 1. The General page's Dispatcharr Connection card.
  const card = page.locator('.settings-section', { has: page.getByRole('heading', { name: 'Dispatcharr Connection' }) })
  await expect(card).toBeVisible()
  await shotElement(page, card, out, '1-general-settings-connection-card.png')

  // 2. The Dispatcharr Connection Settings modal.
  await card.getByRole('button', { name: /Edit/ }).click()
  const modal = page.locator('.modal-container', { hasText: 'Dispatcharr Connection Settings' })
  await expect(modal).toBeVisible()
  await shotElement(page, modal, out, '2-dispatcharr-connection-modal.png')
  await modal.getByRole('button', { name: 'Close' }).click()
  await expect(modal).toHaveCount(0)

  // 3. Backup & Restore: the "Where backups can be sent" card.
  await openApp(page, '#settings/backup-restore')
  const policy = page.locator('.outbound-policy-card')
  await expect(policy).toBeVisible()
  await shotElement(page, policy, out, '3-outbound-policy-card.png')
})

test('[docs:getting-started-screenshots] Sign-in screen', async ({ page }) => {
  test.setTimeout(120_000)
  await start(page, settingsRoutes(), '#channel-manager', false)
  await expect(page.getByRole('button', { name: 'Sign In' })).toBeVisible()
  await mkdir(out, { recursive: true })
  await settle(page)
  await page.screenshot({ path: resolve(out, '1-login-screen.png') })
})



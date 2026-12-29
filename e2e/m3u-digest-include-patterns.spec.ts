import { expect } from '@playwright/test'
import { test } from './fixtures/task-notifications'

// GH #1069 (bead w17a3): digest include patterns cross browser → production
// /api/m3u/digest/settings route → private SQLite, and survive a reload.
test('digest include patterns save through the production settings route and reload', async ({ privateTask }, testInfo) => {
  const { page } = privateTask
  // Only the digest settings domain reaches the private server; the app shell
  // stays intercepted by privateTask, so no live instance is contacted.
  await page.route('**/api/m3u/digest/**', async route => {
    const url = new URL(route.request().url())
    const response = await route.fetch({ url: `http://127.0.0.1:42872${url.pathname}${url.search}` })
    await route.fulfill({ response })
  })
  const openDigest = async () => {
    await page.goto('/#settings/m3u-digest')
    await expect(page.getByRole('textbox', { name: 'Add group include pattern' })).toBeVisible({ timeout: 15000 })
  }

  await openDigest()
  await expect(page.getByText('No group include patterns: every group is in scope')).toBeVisible()
  await page.getByRole('textbox', { name: 'Add group include pattern' }).fill('^Sports')
  await page.getByRole('button', { name: 'Add group include pattern' }).click()
  const stream = page.getByRole('textbox', { name: 'Add stream include pattern' })
  await stream.fill('ESPN')
  await stream.press('Enter')
  await page.getByRole('button', { name: /save digest settings/i }).click()

  await expect.poll(async () => {
    const saved = await page.request.get('http://127.0.0.1:42872/api/m3u/digest/settings')
    const body = await saved.json()
    return [body.include_group_patterns, body.include_stream_patterns]
  }).toEqual([['^Sports'], ['ESPN']])

  await page.reload()
  await openDigest()
  await expect(page.getByRole('button', { name: 'Remove group include pattern ^Sports' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Remove stream include pattern ESPN' })).toBeVisible()
  await page.locator('[data-testid="settings-m3u-digest-section-include-patterns"], .settings-section:has-text("Include Patterns")').first()
    .screenshot({ path: testInfo.outputPath('digest-include-patterns.png') })

  // The production route refuses a pattern its regex engine cannot compile.
  const refused = await page.request.put('http://127.0.0.1:42872/api/m3u/digest/settings', {
    data: { include_stream_patterns: ['(unclosed'] },
  })
  expect(refused.status()).toBe(400)
})

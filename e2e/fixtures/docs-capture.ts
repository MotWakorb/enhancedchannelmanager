/**
 * Shared harness for the gated documentation screenshot specs
 * (e2e/docs-*-screenshots.spec.ts). Not a test file and not a regression
 * fixture: it only exists so the capture specs mock the app the same way.
 *
 * Synthetic data only. Every /api request is answered here, any request that is
 * not to the local preview server is aborted, and every provider, group,
 * channel and stream name below is fictional.
 */
import { expect, type Locator, type Page } from '@playwright/test'
import { mkdir } from 'node:fs/promises'
import { resolve } from 'node:path'

export const CAPTURE_VIEWPORT = { width: 1280, height: 720 }

export function docsOutputDirectory(relative: string): string {
  return resolve(process.cwd(), relative)
}

export type JsonHandler = (url: URL, method: string, post: string | null) => unknown

export function json(body: unknown, status = 200) {
  return { status, contentType: 'application/json', body: JSON.stringify(body) }
}

/**
 * Register mocks. The first entry registered has the LOWEST priority in
 * Playwright, so the catch-all comes first and specific routes override it.
 * `routes` are matched in the order given: later entries win over earlier ones.
 */
export async function installMocks(page: Page, routes: Array<[RegExp, JsonHandler]>) {
  await page.route('**/api/**', (route) => route.fulfill(json([])))
  for (const [pattern, handler] of routes) {
    await page.route(pattern, (route) => {
      const request = route.request()
      const result = handler(new URL(request.url()), request.method(), request.postData())
      return route.fulfill(result && typeof result === 'object' && 'status' in (result as object)
        && 'body' in (result as object) ? result as never : json(result))
    })
  }
  // Nothing may leave the local preview server.
  await page.route((url) => !['127.0.0.1', 'localhost'].includes(url.hostname), (route) => route.abort())
}

export const authRoutes = {
  signedIn: [
    [/\/api\/auth\/status/, () => ({
      require_auth: true, setup_complete: true, enabled_providers: ['local'],
      primary_auth_mode: 'local', smtp_configured: false,
    })],
    [/\/api\/auth\/me/, () => ({
      user: {
        id: 1, username: 'admin', email: 'admin@example.invalid', display_name: null,
        is_admin: true, is_active: true, auth_provider: 'local', external_id: null,
      },
      access_token_expires_in: 1800,
    })],
    [/\/api\/auth\/setup-required/, () => ({ required: false })],
  ],
  signedOut: [
    [/\/api\/auth\/status/, () => ({
      require_auth: true, setup_complete: true, enabled_providers: ['local'],
      primary_auth_mode: 'local', smtp_configured: true,
    })],
    [/\/api\/auth\/me/, () => json({ detail: 'Not authenticated' }, 401)],
    [/\/api\/auth\/setup-required/, () => ({ required: false })],
  ],
} satisfies Record<string, Array<[RegExp, JsonHandler]>>

export const baseRoutes: Array<[RegExp, JsonHandler]> = [
  [/\/api\/health/, () => ({ status: 'healthy', service: 'ECM', version: '0.0.0', release_channel: 'stable' })],
  [/\/api\/notifications/, () => ({ notifications: [], unread_count: 0, total: 0 })],
  [/\/api\/tasks/, () => ({ tasks: [] })],
  [/\/api\/profile-conflict-reviews/, () => ({ reviews: [], total: 0 })],
  [/\/api\/session-start/, () => ({ status: 204, contentType: 'text/plain', body: '' })],
]

export async function settle(page: Page) {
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

/** Full-viewport capture of the current shell: left sidebar, no footer. */
export async function shot(page: Page, directory: string, name: string) {
  await settle(page)
  await expect(page.locator('.primary-sidebar')).toBeVisible()
  await expect(page.locator('footer, .app-footer')).toHaveCount(0)
  await mkdir(directory, { recursive: true })
  await page.screenshot({ path: resolve(directory, name) })
}

/** Cropped capture of one element (cards and dialogs). */
export async function shotElement(page: Page, target: Locator, directory: string, name: string) {
  await settle(page)
  await expect(target).toBeVisible()
  await mkdir(directory, { recursive: true })
  await target.screenshot({ path: resolve(directory, name), animations: 'disabled' })
}

export async function openApp(page: Page, hash: string) {
  await page.goto(`/${hash}`, { waitUntil: 'domcontentloaded' })
  const close = page.getByRole('button', { name: 'Close' })
  if (await close.isVisible().catch(() => false)) await close.click()
  await page.evaluate(() => document.documentElement.setAttribute('data-theme', 'dark'))
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
}

// @vitest-environment node
/**
 * src/test/setup.ts runs before every test file, including one that opts into
 * the node environment. Its browser mocks must skip themselves there instead
 * of crashing on the missing `window`.
 */
import { describe, expect, it } from 'vitest'

describe('test setup under the node environment', () => {
  it('loads without a DOM and installs no browser mocks', () => {
    expect(typeof window).toBe('undefined')
    expect(typeof document).toBe('undefined')
    expect('matchMedia' in globalThis).toBe(false)
    expect('ResizeObserver' in globalThis).toBe(false)
    expect('IntersectionObserver' in globalThis).toBe(false)
  })
})

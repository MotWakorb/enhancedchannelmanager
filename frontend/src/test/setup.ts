/**
 * Test setup file - runs before each test file.
 *
 * Configures:
 * - jest-dom matchers for DOM assertions
 * - Cleanup after each test
 * - Global test utilities
 * - MSW server setup (when handlers are defined)
 */
import '@testing-library/jest-dom'
import type { TestingLibraryMatchers } from '@testing-library/jest-dom/matchers'
import { cleanup } from '@testing-library/react'
import { afterEach, beforeEach, vi } from 'vitest'
import { installJsdomBlobBridge } from './jsdomBlobBridge'

// Vitest 5 types custom matchers through its own `Matchers<R, T>` interface
// and no longer reads the global `jest.Matchers` that jest-dom 7 augments.
// The import above still registers the matchers at runtime; this declaration
// gives `expect(...)` their types.
declare module 'vitest' {
  // eslint-disable-next-line @typescript-eslint/no-empty-object-type, @typescript-eslint/no-unused-vars
  interface Matchers<R, T> extends TestingLibraryMatchers<unknown, R> {}
}

// File names and FormData file bytes in request bodies; see the module.
installJsdomBlobBridge()

// Cleanup after each test case (e.g. clearing jsdom)
afterEach(() => {
  cleanup()
})

// Ensure navigator.clipboard is writable before every test.
// jsdom / vitest may (re-)define it as a getter-only accessor; this beforeEach
// walks the prototype chain and forces a writable data property.
function ensureClipboardWritable() {
  let obj: object | null = navigator;
  while (obj) {
    const desc = Object.getOwnPropertyDescriptor(obj, 'clipboard');
    if (desc && (desc.get || (!desc.writable && !desc.set))) {
      Object.defineProperty(obj, 'clipboard', {
        value: {
          writeText: vi.fn().mockResolvedValue(undefined),
          readText: vi.fn().mockResolvedValue(''),
        },
        writable: true,
        configurable: true,
      });
    }
    obj = Object.getPrototypeOf(obj);
  }
  // Guarantee an own writable property on navigator itself
  if (!Object.getOwnPropertyDescriptor(navigator, 'clipboard')?.writable) {
    Object.defineProperty(navigator, 'clipboard', {
      value: {
        writeText: vi.fn().mockResolvedValue(undefined),
        readText: vi.fn().mockResolvedValue(''),
      },
      writable: true,
      configurable: true,
    });
  }
}

// A `// @vitest-environment node` file has no DOM: skip the browser mocks.
const hasDom = typeof window !== 'undefined'

beforeEach(() => {
  if (hasDom) ensureClipboardWritable();
})

// Mock window.matchMedia (used by responsive components)
if (hasDom) Object.defineProperty(window, 'matchMedia', {
  writable: true,
  value: vi.fn().mockImplementation((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(), // deprecated
    removeListener: vi.fn(), // deprecated
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })),
})

// Mock ResizeObserver (used by some UI components)
class ResizeObserverMock {
  constructor(_callback?: ResizeObserverCallback) {}
  observe = vi.fn()
  unobserve = vi.fn()
  disconnect = vi.fn()
}
if (hasDom) window.ResizeObserver = ResizeObserverMock

// Mock IntersectionObserver (used by lazy loading, infinite scroll)
class IntersectionObserverMock {
  readonly root: Element | null = null
  readonly rootMargin: string = ''
  readonly thresholds: ReadonlyArray<number> = []
  constructor(_callback: IntersectionObserverCallback) {}

  observe = vi.fn()
  unobserve = vi.fn()
  disconnect = vi.fn()
  takeRecords = vi.fn().mockReturnValue([])
}
if (hasDom) {
  window.IntersectionObserver = IntersectionObserverMock as unknown as typeof IntersectionObserver
}

// Run once at file scope too (covers beforeAll blocks that run before beforeEach)
if (hasDom) ensureClipboardWritable();

// Mock scrollTo (JSDOM doesn't implement it)
if (hasDom) {
  Element.prototype.scrollTo = vi.fn() as unknown as typeof Element.prototype.scrollTo
  window.scrollTo = vi.fn() as unknown as typeof window.scrollTo
}

// Mock fetch if not using MSW (basic mock, MSW preferred for API mocking)
// Uncomment if needed:
// global.fetch = vi.fn()

// Suppress console.error for expected errors during tests
// Uncomment to reduce test noise:
// const originalError = console.error
// beforeAll(() => {
//   console.error = (...args: unknown[]) => {
//     if (
//       typeof args[0] === 'string' &&
//       args[0].includes('Warning: ReactDOM.render is no longer supported')
//     ) {
//       return
//     }
//     originalError.call(console, ...args)
//   }
// })
// afterAll(() => {
//   console.error = originalError
// })

// Set up global test timeout (optional)
// vi.setConfig({ testTimeout: 10000 })

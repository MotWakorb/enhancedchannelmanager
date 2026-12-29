/**
 * Bridge jsdom Blob/File/FormData bodies into Node's fetch `Request`.
 *
 * Vitest's jsdom environment replaces the global `Request` with a subclass of
 * Node's that converts a jsdom `FormData` or `Blob` body into Node's own
 * classes, because Node's fetch cannot read jsdom objects. To copy a Blob's
 * bytes it reaches into jsdom's internal "impl" object. Vitest 4 finds that
 * object through an own `Symbol(impl)` property and reads `impl._buffer`:
 *
 * - jsdom 28 renamed `_buffer` to `_bytes`, so on jsdom 28 and 29 every File in
 *   a FormData upload silently reached the MSW handler as the text "undefined".
 * - jsdom 30.1 dropped the own symbol (the impl is now a private field), so on
 *   jsdom 31 the same upload throws "Cannot read properties of undefined
 *   (reading '_buffer')".
 *
 * Vitest 5 fixed that byte access by reading the impl through jsdom's exported
 * `implForWrapper` and accepting either field name, but its FormData
 * conversion (checked on 5.1.2 and 5.2.0-beta.1) still falls short:
 *
 * - It appends each file as a plain Node Blob, so every file part reaches the
 *   handler named "blob" instead of the File's name.
 * - It builds a Node FormData, and Node 24's fetch cannot stream one that holds
 *   a Blob once jsdom's File/Blob shadow Node's globals: on Node 24.13 reading
 *   the body hangs, and on Node 24.23 every file part arrives empty. Node 22
 *   is unaffected.
 *
 * So this module converts jsdom bodies before Vitest's subclass sees them,
 * using the same byte access as Vitest 5. A FormData body is serialized into
 * one multipart/form-data Node Blob (the same encoding Node's fetch produces),
 * keeping each File's name; a plain Blob body streams on every Node version.
 *
 * Remove this module once Vitest's jsdom FormData conversion keeps file names
 * and file bytes on Node 24 (enhancedchannelmanager-wf6dq.7). It is
 * test-environment plumbing only; browsers need none of it.
 */
import { Blob as NodeBufferBlob } from 'node:buffer'
import { createRequire } from 'node:module'

interface JsdomBlobImpl {
  _bytes?: Uint8Array<ArrayBuffer>
  _buffer?: Uint8Array<ArrayBuffer>
}

type ImplForWrapper = (wrapper: unknown) => JsdomBlobImpl | null

function loadImplForWrapper(): ImplForWrapper {
  const require = createRequire(import.meta.url)
  // jsdom 28.1 moved its generated bindings; jsdom has no "exports" map, so
  // both subpaths resolve. Same lookup order as Vitest 5.
  for (const id of [
    'jsdom/lib/generated/idl/utils.js',
    'jsdom/lib/jsdom/living/generated/utils.js',
  ]) {
    try {
      const { implForWrapper } = require(id) as { implForWrapper?: unknown }
      if (typeof implForWrapper === 'function') return implForWrapper as ImplForWrapper
    } catch {
      // Try the next location.
    }
  }
  throw new Error('jsdomBlobBridge: jsdom no longer exports implForWrapper')
}

// Multipart field escaping and line-break normalization, as Node's fetch
// (undici) applies them when it serializes a FormData.
const escapeQuoted = (value: string): string =>
  value.replace(/\n/g, '%0A').replace(/\r/g, '%0D').replace(/"/g, '%22')
const normalizeLineBreaks = (value: string): string => value.replace(/\r?\n|\r/g, '\r\n')

/** Read a jsdom Blob's bytes through its impl; exported for the fail-loud test. */
export function readJsdomBlobBytes(
  blob: Blob,
  implForWrapper: ImplForWrapper,
): Uint8Array<ArrayBuffer> {
  const impl = implForWrapper(blob)
  const bytes = impl?._bytes ?? impl?._buffer
  if (!(bytes instanceof Uint8Array)) {
    // Fail loudly: sending empty or "undefined" bytes is the bug this fixes.
    throw new TypeError('jsdomBlobBridge: cannot read the bytes of a jsdom Blob')
  }
  return bytes
}

export function installJsdomBlobBridge(): void {
  // A `// @vitest-environment node` file has no jsdom window and needs no bridge.
  if (typeof window === 'undefined') return
  const implForWrapper = loadImplForWrapper()
  const JsdomBlob = window.Blob
  const JsdomFile = window.File
  const JsdomFormData = window.FormData
  // Node's own Blob: the jsdom environment replaced the Blob global with jsdom's.
  const NodeBlob = NodeBufferBlob as unknown as typeof Blob
  if (NodeBlob === JsdomBlob) throw new Error('jsdomBlobBridge: Blob is not Node\'s')

  const bytesOf = (blob: Blob): Uint8Array<ArrayBuffer> => readJsdomBlobBytes(blob, implForWrapper)

  const toNodeBlob = (blob: Blob): Blob => new NodeBlob([bytesOf(blob)], { type: blob.type })

  // The Blob's type becomes the request Content-Type unless the caller set one,
  // which is how a FormData body behaves too.
  const toMultipartBlob = (formData: FormData): Blob => {
    const boundary = `----jsdom-bridge-${Math.random().toString(16).slice(2)}${Date.now().toString(16)}`
    const parts: (string | Uint8Array<ArrayBuffer>)[] = []
    // A FormData entry is a string or a File (an appended Blob becomes a File).
    formData.forEach((value, key) => {
      const name = escapeQuoted(normalizeLineBreaks(key))
      parts.push(`--${boundary}\r\nContent-Disposition: form-data; name="${name}"`)
      if (value instanceof JsdomFile) {
        parts.push(
          `; filename="${escapeQuoted(value.name)}"\r\n` +
            `Content-Type: ${value.type || 'application/octet-stream'}\r\n\r\n`,
          bytesOf(value),
          '\r\n',
        )
      } else {
        parts.push(`\r\n\r\n${normalizeLineBreaks(value)}\r\n`)
      }
    })
    parts.push(`--${boundary}--\r\n`)
    return new NodeBlob(parts, { type: `multipart/form-data; boundary=${boundary}` })
  }

  const VitestRequest = globalThis.Request
  class BridgedRequest extends VitestRequest {
    constructor(input: RequestInfo | URL, init?: RequestInit) {
      const body = init?.body
      if (body instanceof JsdomFormData) init = { ...init, body: toMultipartBlob(body) }
      else if (body instanceof JsdomBlob) init = { ...init, body: toNodeBlob(body) }
      super(input, init)
    }
  }
  globalThis.Request = BridgedRequest

  const VitestURL = globalThis.URL
  const createObjectURL = VitestURL.createObjectURL.bind(VitestURL)
  VitestURL.createObjectURL = (obj: Blob | MediaSource): string =>
    createObjectURL(obj instanceof JsdomBlob ? toNodeBlob(obj) : obj)
}

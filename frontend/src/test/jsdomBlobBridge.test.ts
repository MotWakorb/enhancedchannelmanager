/**
 * The jsdom Blob bridge (installed by setup.ts) carries real bytes and file
 * names into Node's Request. Without it, Vitest 5 names every file part "blob",
 * and on Node 24 a File in a FormData body arrives empty or never finishes
 * streaming. (Vitest 4 on jsdom 31 threw; on jsdom 28-29 it sent "undefined".)
 *
 * Bodies are read back as raw text, not with formData(): on Node 24, parsing
 * multipart hangs once jsdom's File/Blob shadow Node's (jsdom 29 as well).
 */
import { describe, expect, it } from 'vitest'
import { readJsdomBlobBytes } from './jsdomBlobBridge'

function multipartPart(name: string, filename: string, type: string, content: string): string {
  return (
    `Content-Disposition: form-data; name="${name}"; filename="${filename}"\r\n` +
    `Content-Type: ${type}\r\n\r\n${content}\r\n`
  )
}

describe('jsdomBlobBridge', () => {
  it('sends a jsdom File inside FormData with its bytes, name and type', async () => {
    const form = new FormData()
    form.append('file', new File(['channel_number,name\n101,ESPN HD'], 'test.csv', { type: 'text/csv' }))
    form.append('mode', 'merge')

    const request = new Request('http://localhost/upload', { method: 'POST', body: form })
    const body = await request.text()

    expect(request.headers.get('content-type')).toMatch(/^multipart\/form-data; boundary=/)
    expect(body).toContain(multipartPart('file', 'test.csv', 'text/csv', 'channel_number,name\n101,ESPN HD'))
    expect(body).toContain('Content-Disposition: form-data; name="mode"\r\n\r\nmerge\r\n')
  })

  it('sends a jsdom Blob body with its bytes and type', async () => {
    const blob = new Blob(['{"a":1}'], { type: 'application/json' })
    const request = new Request('http://localhost/upload', { method: 'POST', body: blob })

    expect(request.headers.get('content-type')).toBe('application/json')
    expect(await request.text()).toBe('{"a":1}')
  })

  it('keeps non-ASCII bytes intact', async () => {
    const form = new FormData()
    form.append('file', new File(['Télé 5 – ünïcode'], 'u.csv', { type: 'text/csv' }))
    const body = await new Request('http://localhost/u', { method: 'POST', body: form }).text()

    expect(body).toContain(multipartPart('file', 'u.csv', 'text/csv', 'Télé 5 – ünïcode'))
  })

  it('throws instead of sending placeholder bytes when the impl has neither _bytes nor _buffer', () => {
    const blob = new Blob(['x'])
    expect(() => readJsdomBlobBytes(blob, () => ({}))).toThrow(TypeError)
    expect(() => readJsdomBlobBytes(blob, () => null)).toThrow(
      'jsdomBlobBridge: cannot read the bytes of a jsdom Blob',
    )
  })

  it('creates an object URL for a jsdom Blob', () => {
    const url = URL.createObjectURL(new Blob(['x'], { type: 'text/plain' }))
    expect(url.startsWith('blob:')).toBe(true)
    URL.revokeObjectURL(url)
  })
})

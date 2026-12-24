/**
 * The base-URL normalization a settings save applies before it compares a
 * media server's base URL with the stored one (bead ivxuv).
 *
 * A port of `_base_url_syntax` in `backend/routers/settings.py`, which follows
 * Python's `urllib.parse.urlparse`: the scheme is lowercased, the host is kept
 * as typed, and everything after the authority (path, query, fragment) is
 * dropped. Both are held to `outboundBaseUrlVectors.json`. The Settings page
 * uses it so it asks for the API key or token exactly when the save would see
 * a new base URL, not for a trailing slash the save drops anyway.
 */

/** Python's `url.lstrip(_WHATWG_C0_CONTROL_OR_SPACE)`: U+0000 to U+0020. */
function stripLeadingC0OrSpace(text: string): string {
  let start = 0;
  while (start < text.length && text.charCodeAt(start) <= 0x20) start += 1;
  return text.slice(start);
}

function isAscii(text: string): boolean {
  for (let i = 0; i < text.length; i += 1) {
    if (text.charCodeAt(i) > 0x7f) return false;
  }
  return true;
}

/** Python's `_UNSAFE_URL_BYTES_TO_REMOVE`, applied after the strip. */
const UNSAFE_URL_CHARACTERS = /[\t\r\n]/g;
const SCHEME = /^[A-Za-z][A-Za-z0-9+.-]*$/;
const DIGITS = /^[0-9]+$/;

/** Python's `SplitResult.port`: true when `.port` would raise. */
function invalidPort(port: string): boolean {
  if (port === '') return false;
  return !DIGITS.test(port) || Number(port) > 65535;
}

/**
 * `scheme://netloc` as the save stores it, or `null` when the save refuses
 * the URL as malformed (no http(s) scheme, no host, a bad port). Non-ASCII
 * authorities also give `null`: Python applies an NFKC check to them that is
 * not ported, so the caller falls back to the raw text and may ask for the
 * secret where the save would not, never the other way round.
 */
export function normalizeOutboundBaseUrl(raw: string): string | null {
  if (!raw) return null;
  let url = stripLeadingC0OrSpace(raw).replace(UNSAFE_URL_CHARACTERS, '');

  let scheme = '';
  const colon = url.indexOf(':');
  if (colon > 0 && SCHEME.test(url.slice(0, colon))) {
    scheme = url.slice(0, colon).toLowerCase();
    url = url.slice(colon + 1);
  }
  if (scheme !== 'http' && scheme !== 'https') return null;
  if (!url.startsWith('//')) return null;

  const rest = url.slice(2);
  const end = rest.search(/[/?#]/);
  const netloc = end === -1 ? rest : rest.slice(0, end);
  if (!isAscii(netloc)) return null;
  if (netloc.includes('[') !== netloc.includes(']')) return null;

  const hostinfo = netloc.slice(netloc.lastIndexOf('@') + 1);
  let hostname: string;
  let port: string;
  const bracket = hostinfo.indexOf('[');
  if (bracket !== -1) {
    const inner = hostinfo.slice(bracket + 1);
    const close = inner.indexOf(']');
    hostname = close === -1 ? inner : inner.slice(0, close);
    const after = close === -1 ? '' : inner.slice(close + 1);
    const portColon = after.indexOf(':');
    port = portColon === -1 ? '' : after.slice(portColon + 1);
    try {
      new URL(`http://[${hostname}]`);
    } catch {
      return null;
    }
  } else {
    const portColon = hostinfo.indexOf(':');
    hostname = portColon === -1 ? hostinfo : hostinfo.slice(0, portColon);
    port = portColon === -1 ? '' : hostinfo.slice(portColon + 1);
  }
  if (!hostname) return null;
  if (invalidPort(port)) return null;
  return `${scheme}://${netloc}`;
}

/**
 * Whether a save of `typed` moves the base URL away from `saved`, as the
 * backend's `destination_changed` decides it: the typed text as sent, then its
 * normalized form against the saved value and the saved value's normalized
 * form. The saved side matters for a sync target, which stores its base URL
 * with its path (bead ev1y8); a settings URL is already stored normalized.
 */
export function baseUrlChanged(typed: string, saved: string): boolean {
  if (typed === saved) return false;
  const normalized = normalizeOutboundBaseUrl(typed);
  if (normalized === null) return true;
  if (normalized === saved) return false;
  return !saved || normalized !== normalizeOutboundBaseUrl(saved);
}

/**
 * The base URL a successful save stored for `typed`: the saved value when it
 * is resent unchanged, otherwise the normalized form the save writes.
 */
export function savedBaseUrl(typed: string, saved: string): string {
  if (typed === saved || !typed) return typed;
  return normalizeOutboundBaseUrl(typed) ?? typed;
}

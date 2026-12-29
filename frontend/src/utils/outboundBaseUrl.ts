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
  const parsed = parseOutboundBaseUrl(raw);
  return parsed && `${parsed.scheme}://${parsed.netloc}`;
}

/**
 * The scheme, authority and everything after the authority, as Python's
 * `urlsplit` reads them, or `null` when the save refuses the URL.
 *
 * `ipv6Zone` admits an IPv6 zone (`[fe80::1%25eth0]`), which Python accepts
 * and the browser's URL parser does not. Only the sync target key uses it, so
 * the Settings page's comparison is unchanged.
 */
function parseOutboundBaseUrl(
  raw: string,
  { ipv6Zone = false }: { ipv6Zone?: boolean } = {},
): { scheme: string; netloc: string; remainder: string } | null {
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
    let address = hostname;
    const zone = ipv6Zone ? hostname.indexOf('%') : -1;
    if (zone !== -1) {
      const scope = hostname.slice(zone + 1);
      if (scope === '' || scope.includes('%')) return null;
      address = hostname.slice(0, zone);
    }
    try {
      new URL(`http://[${address}]`);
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
  return { scheme, netloc, remainder: end === -1 ? '' : rest.slice(end) };
}

/**
 * Whether a save of `typed` moves the base URL away from `saved`, as the
 * backend decides it: the typed text as sent, then its normalized form.
 */
export function baseUrlChanged(typed: string, saved: string): boolean {
  if (typed === saved) return false;
  return (normalizeOutboundBaseUrl(typed) ?? typed) !== saved;
}

/**
 * The base URL a successful save stored for `typed`: the saved value when it
 * is resent unchanged, otherwise the normalized form the save writes.
 */
export function savedBaseUrl(typed: string, saved: string): string {
  if (typed === saved || !typed) return typed;
  return normalizeOutboundBaseUrl(typed) ?? typed;
}

/**
 * A sync target base URL as the backend compares it (bead ev1y8), or `null`
 * when the save refuses it. A port of `sync_target_base_url_key` in
 * `backend/routers/settings.py`; both are held to
 * `syncTargetBaseUrlVectors.json`.
 *
 * A sync target sends every request to `base_url + path`, so behind a
 * path-routed proxy the path selects the instance: unlike the Settings URLs,
 * the path is part of the destination. The key is the scheme and host in
 * lower case (an IPv6 zone after `%` kept as typed), the userinfo and port as
 * typed, the path without trailing slashes, and any query or fragment. A
 * non-ASCII authority gives `null`, as in the backend.
 */
export function syncTargetBaseUrlKey(raw: string): string | null {
  const parsed = parseOutboundBaseUrl(raw, { ipv6Zone: true });
  if (!parsed) return null;
  const at = parsed.netloc.lastIndexOf('@');
  const hostinfo = parsed.netloc.slice(at + 1);
  // An IPv6 zone keeps its case, as in the backend; the rest of the host is
  // lower-cased.
  const zone = hostinfo.startsWith('[') ? hostinfo.indexOf('%') : -1;
  const host =
    zone === -1
      ? hostinfo.toLowerCase()
      : hostinfo.slice(0, zone).toLowerCase() + hostinfo.slice(zone);
  const netloc = parsed.netloc.slice(0, at + 1) + host;
  let path = parsed.remainder;
  let fragment = '';
  let query = '';
  const hash = path.indexOf('#');
  if (hash !== -1) {
    fragment = path.slice(hash + 1);
    path = path.slice(0, hash);
  }
  const question = path.indexOf('?');
  if (question !== -1) {
    query = path.slice(question + 1);
    path = path.slice(0, question);
  }
  let key = `${parsed.scheme}://${netloc}${path.replace(/\/+$/, '')}`;
  if (query) key += `?${query}`;
  if (fragment) key += `#${fragment}`;
  return key;
}

/**
 * Whether an update of a sync target to `typed` moves its base URL away from
 * `saved`, as the backend's `destination_changed` decides it. A path change
 * is a move; a trailing slash or the case of the scheme or host is not. A URL
 * that does not parse here is a move, so the form may ask where the backend
 * would not, never the other way round.
 */
export function syncTargetBaseUrlChanged(typed: string, saved: string): boolean {
  if (!typed || typed === saved) return false;
  const key = syncTargetBaseUrlKey(typed);
  return key === null || key !== syncTargetBaseUrlKey(saved);
}

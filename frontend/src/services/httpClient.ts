/**
 * Shared HTTP client utilities.
 *
 * Provides fetchJson, fetchText, and buildQuery used by api.ts and channelPipelineApi.ts.
 * Includes automatic 401 token refresh retry logic.
 */
import { logger } from '../utils/logger';

/** HTTP error with status code so callers can distinguish auth errors from server errors. */
export class HttpError extends Error {
  status: number;
  detail: unknown;
  /** Raw ``Retry-After`` response header, when the server sent one. */
  retryAfter: string | null;
  constructor(message: string, status: number, detail?: unknown, retryAfter: string | null = null) {
    super(message);
    this.name = 'HttpError';
    this.status = status;
    this.detail = detail;
    this.retryAfter = retryAfter;
  }
}

/** The ``{error: {code, message, details}}`` envelope some routes return as
 *  ``detail`` (regex lint, normalization condition-type refusal). */
function nestedErrorMessage(detail: unknown): string | null {
  if (detail === null || typeof detail !== 'object') return null;
  const error = (detail as Record<string, unknown>).error;
  if (error === null || typeof error !== 'object') return null;
  const message = (error as Record<string, unknown>).message;
  return typeof message === 'string' ? message : null;
}

/** Extract a human-readable message from a FastAPI error detail field. */
function extractDetail(detail: unknown): string {
  let msg: string;
  const nested = nestedErrorMessage(detail);
  if (typeof detail === 'string') {
    msg = detail;
  } else if (Array.isArray(detail)) {
    // FastAPI validation errors: [{loc: [...], msg: "...", type: "..."}]
    msg = detail.map((e: Record<string, unknown>) => e.msg || JSON.stringify(e)).join('; ');
  } else if (
    detail !== null &&
    typeof detail === 'object' &&
    typeof (detail as Record<string, unknown>).message === 'string'
  ) {
    msg = (detail as Record<string, string>).message;
  } else if (nested !== null) {
    msg = nested;
  } else {
    msg = 'Request failed';
  }
  return msg.trim() || 'Server returned an empty error';
}

async function httpErrorFromResponse(response: Response): Promise<HttpError> {
  let message = response.statusText;
  let detail: unknown;
  try {
    const errorBody = await response.json();
    if (errorBody.detail !== undefined) {
      detail = errorBody.detail;
      message = extractDetail(detail);
    }
  } catch {
    // Response body isn't JSON or couldn't be parsed
  }
  return new HttpError(message, response.status, detail, response.headers.get('Retry-After'));
}

/**
 * Build a query string from an object of parameters.
 * Filters out undefined/null values and converts to string.
 */
export function buildQuery(params: Record<string, string | number | boolean | undefined | null>): string {
  const searchParams = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') {
      searchParams.set(key, String(value));
    }
  }
  const query = searchParams.toString();
  return query ? `?${query}` : '';
}

// Token refresh state — shared across all concurrent requests
let refreshPromise: Promise<boolean> | null = null;

/**
 * Listener invoked after every successful token refresh (reactive 401 retry
 * or proactive timer). Receives the new access token lifetime in seconds, or
 * null when the server did not report one (older backend).
 */
type TokenRefreshListener = (expiresInSeconds: number | null) => void;

const tokenRefreshListeners = new Set<TokenRefreshListener>();

/**
 * Subscribe to successful token refreshes (bd-3ymo4). Used by useAuth to
 * reschedule its proactive refresh timer whenever a refresh happens through
 * ANY path (proactive timer or reactive 401 retry), so the timer always
 * tracks the newest token. Returns an unsubscribe function.
 */
export function subscribeTokenRefresh(listener: TokenRefreshListener): () => void {
  tokenRefreshListeners.add(listener);
  return () => tokenRefreshListeners.delete(listener);
}

function notifyTokenRefresh(expiresInSeconds: number | null): void {
  for (const listener of tokenRefreshListeners) {
    try {
      listener(expiresInSeconds);
    } catch (err) {
      logger.error('Token refresh listener failed:', err);
    }
  }
}

/**
 * Perform the actual refresh call. Never throws — resolves true/false.
 */
async function performTokenRefresh(): Promise<boolean> {
  try {
    logger.info('Refreshing access token...');
    const response = await fetch('/api/auth/refresh', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
    });
    if (response.ok) {
      logger.info('Token refresh successful');
      // Surface the new token lifetime (if the server reports it) so the
      // proactive refresh timer can reschedule. Body parse is best-effort.
      let expiresIn: number | null = null;
      try {
        const body = await response.json();
        if (typeof body?.access_token_expires_in === 'number') {
          expiresIn = body.access_token_expires_in;
        }
      } catch {
        // Body not JSON or already consumed — lifetime stays unknown
      }
      notifyTokenRefresh(expiresIn);
      return true;
    }
    logger.error(`Token refresh failed: ${response.status}`);
    return false;
  } catch (err) {
    logger.error('Token refresh request failed:', err);
    return false;
  }
}

/**
 * Run the refresh while holding the cross-tab 'ecm-token-refresh' Web Lock
 * when the Locks API is available (bd-x67qe). The refreshPromise mutex is
 * per-tab; two tabs crossing the token-expiry boundary can still race
 * POST /auth/refresh with the same pre-rotation cookie — the rotated-away
 * loser used to hard-logout its tab. Holding a browser-wide lock serializes
 * the tabs (the second one refreshes with the winner's already-rotated
 * cookie); server-side, the superseded token stays acceptable until its
 * successor is actually used (rotation confirmation, bead upkp1), which
 * covers whatever the lock cannot: two different browsers, or a response
 * this tab never received because it navigated mid-flight. Falls back
 * silently to the direct path on browsers without the Locks API.
 */
async function refreshHoldingCrossTabLock(): Promise<boolean> {
  const locks =
    typeof navigator !== 'undefined' ? navigator.locks : undefined;
  if (locks?.request) {
    let refreshed = false;
    try {
      await locks.request('ecm-token-refresh', async () => {
        refreshed = await performTokenRefresh();
      });
      return refreshed;
    } catch (err) {
      // Lock machinery failure only — performTokenRefresh never throws.
      // Degrade to the per-tab path rather than failing the refresh.
      logger.warn('Web Locks unavailable for token refresh, using per-tab fallback:', err);
      return performTokenRefresh();
    }
  }
  return performTokenRefresh();
}

/**
 * Attempt to refresh the access token via the refresh endpoint.
 * Uses a mutex so concurrent 401s only trigger one refresh per tab, plus a
 * cross-tab Web Lock (when available) so concurrent TABS only trigger one
 * refresh at a time (bd-x67qe).
 * Returns true if refresh succeeded, false otherwise.
 *
 * Exported so useAuth's proactive refresh timer reuses this single refresh
 * path (same mutex) instead of creating a second one (bd-3ymo4).
 */
export async function tryRefreshToken(): Promise<boolean> {
  if (refreshPromise) return refreshPromise;

  refreshPromise = refreshHoldingCrossTabLock().finally(() => {
    refreshPromise = null;
  });

  return refreshPromise;
}

/**
 * True when `error` is the rejection of a request its own caller cancelled:
 * an AbortError, or any rejection once the request's signal has aborted
 * (`controller.abort(reason)` rejects with `reason`, which need not be one).
 */
function isAbort(error: unknown, signal?: AbortSignal | null): boolean {
  return (error instanceof Error && error.name === 'AbortError') || signal?.aborted === true;
}

/** Check if a URL is the refresh endpoint itself (to avoid infinite loops). */
function isRefreshRequest(url: string): boolean {
  return url.includes('/auth/refresh');
}

/**
 * Fetch JSON with error handling and automatic 401 token refresh.
 */
export async function fetchJson<T>(url: string, options?: RequestInit, logPrefix = 'API'): Promise<T> {
  const method = options?.method || 'GET';
  logger.debug(`${logPrefix} request: ${method} ${url}`);

  try {
    const response = await fetch(url, {
      ...options,
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
        ...options?.headers,
      },
    });

    // On 401, try refreshing the token and retry once
    if (response.status === 401 && !isRefreshRequest(url)) {
      const refreshed = await tryRefreshToken();
      if (refreshed) {
        logger.debug(`${logPrefix} retrying after token refresh: ${method} ${url}`);
        const retryResponse = await fetch(url, {
          ...options,
          credentials: 'include',
          headers: {
            'Content-Type': 'application/json',
            ...options?.headers,
          },
        });

        if (!retryResponse.ok) {
          const httpError = await httpErrorFromResponse(retryResponse);
          logger.error(`${logPrefix} error after retry: ${method} ${url} - ${retryResponse.status} ${httpError.message}`);
          throw httpError;
        }

        if (retryResponse.status === 204) {
          logger.info(`${logPrefix} success (after refresh): ${method} ${url} - ${retryResponse.status}`);
          return undefined as T;
        }
        const data = await retryResponse.json();
        logger.info(`${logPrefix} success (after refresh): ${method} ${url} - ${retryResponse.status}`);
        return data;
      }
    }

    if (!response.ok) {
      const httpError = await httpErrorFromResponse(response);
      logger.error(`${logPrefix} error: ${method} ${url} - ${response.status} ${httpError.message}`);
      throw httpError;
    }

    // 204 No Content has no body to parse
    if (response.status === 204) {
      logger.info(`${logPrefix} success: ${method} ${url} - ${response.status}`);
      return undefined as T;
    }

    const data = await response.json();
    logger.info(`${logPrefix} success: ${method} ${url} - ${response.status}`);
    return data;
  } catch (error) {
    // An abort (unmount, a cancelled run) is expected, not a failure. The
    // caller still sees the rejection (bead enhancedchannelmanager-4x5c9).
    if (isAbort(error, options?.signal)) {
      logger.debug(`${logPrefix} request aborted: ${method} ${url}`);
      throw error;
    }
    logger.exception(`${logPrefix} request failed: ${method} ${url}`, error as Error);
    throw error;
  }
}

/**
 * Fetch text content with error handling and automatic 401 token refresh.
 */
export async function fetchText(url: string, options?: RequestInit, logPrefix = 'API'): Promise<string> {
  const method = options?.method || 'GET';
  logger.debug(`${logPrefix} request (text): ${method} ${url}`);

  try {
    const response = await fetch(url, {
      ...options,
      credentials: 'include',
    });

    // On 401, try refreshing the token and retry once
    if (response.status === 401 && !isRefreshRequest(url)) {
      const refreshed = await tryRefreshToken();
      if (refreshed) {
        logger.debug(`${logPrefix} retrying after token refresh: ${method} ${url}`);
        const retryResponse = await fetch(url, {
          ...options,
          credentials: 'include',
        });

        if (!retryResponse.ok) {
          const httpError = await httpErrorFromResponse(retryResponse);
          logger.error(`${logPrefix} error after retry: ${method} ${url} - ${retryResponse.status} ${httpError.message}`);
          throw httpError;
        }

        const text = await retryResponse.text();
        logger.info(`${logPrefix} success (after refresh): ${method} ${url} - ${retryResponse.status}`);
        return text;
      }
    }

    if (!response.ok) {
      const httpError = await httpErrorFromResponse(response);
      logger.error(`${logPrefix} error: ${method} ${url} - ${response.status} ${httpError.message}`);
      throw httpError;
    }

    const text = await response.text();
    logger.info(`${logPrefix} success: ${method} ${url} - ${response.status}`);
    return text;
  } catch (error) {
    // An abort (unmount, a cancelled run) is expected, not a failure. The
    // caller still sees the rejection (bead enhancedchannelmanager-4x5c9).
    if (isAbort(error, options?.signal)) {
      logger.debug(`${logPrefix} request aborted: ${method} ${url}`);
      throw error;
    }
    logger.exception(`${logPrefix} request failed: ${method} ${url}`, error as Error);
    throw error;
  }
}

/** Longest refusal message fetchRefusalDetail returns, ellipsis included. */
export const REFUSAL_DETAIL_MAX_LENGTH = 300;
/** Most of an error body fetchRefusalDetail reads. An ECM refusal is far smaller. */
const REFUSAL_BODY_MAX_BYTES = 8 * 1024;
// eslint-disable-next-line no-control-regex -- matching control characters is the point: they are flattened to spaces
const CONTROL_CHARS_RE = /[\u0000-\u001f\u007f]+/g;

async function readBounded(response: Response, maxBytes: number): Promise<string | null> {
  const reader = response.body?.getReader();
  if (!reader) return null;
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBytes) return null;
      chunks.push(value);
    }
  } finally {
    reader.cancel().catch(() => {});
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return new TextDecoder().decode(bytes);
}

/**
 * The server's refusal message for a failed GET of `url`, or `null`.
 *
 * For a request made outside this client, such as the stream preview, which
 * mpegts.js loads and reports by HTTP status alone (bead
 * enhancedchannelmanager-6z7ws). Requests `url` again with the same
 * credentials. A success response is abandoned unread; for a failure, only a
 * string `detail` from a JSON body of at most 8 KiB is taken, with control
 * characters flattened and the length bounded. Nothing else in the body, and
 * never the URL, reaches the caller. Display the result as text.
 */
export async function fetchRefusalDetail(url: string): Promise<string | null> {
  const controller = new AbortController();
  try {
    const response = await fetch(url, { credentials: 'include', signal: controller.signal });
    if (response.ok || !(response.headers.get('Content-Type') ?? '').includes('application/json')) {
      return null;
    }
    const text = await readBounded(response, REFUSAL_BODY_MAX_BYTES);
    if (text === null) return null;
    const body: unknown = JSON.parse(text);
    const detail = body !== null && typeof body === 'object' ? (body as Record<string, unknown>).detail : undefined;
    if (typeof detail !== 'string') return null;
    const clean = detail.replace(CONTROL_CHARS_RE, ' ').replace(/\s+/g, ' ').trim();
    if (!clean) return null;
    return clean.length > REFUSAL_DETAIL_MAX_LENGTH
      ? `${clean.slice(0, REFUSAL_DETAIL_MAX_LENGTH - 1)}…`
      : clean;
  } catch (error) {
    logger.debug('fetchRefusalDetail: no refusal detail', error);
    return null;
  } finally {
    // Never keep a response open: a preview that now succeeds would stream.
    controller.abort();
  }
}

/** Most retries fetchJsonRetrying503 makes after the first 503. */
export const RETRY_503_MAX_RETRIES = 4;
const RETRY_503_DEFAULT_SECONDS = 15;
const RETRY_503_MIN_SECONDS = 1;
const RETRY_503_MAX_SECONDS = 30;

/**
 * Delay before retrying a 503, from its ``Retry-After`` header: whole or
 * decimal seconds, clamped to 1..30. Absent, negative or unparseable values
 * (including the HTTP-date form) wait the 15s default.
 */
export function retryAfterDelayMs(header: string | null | undefined): number {
  const trimmed = (header ?? '').trim();
  const seconds = /^\d+(\.\d+)?$/.test(trimmed) ? Number(trimmed) : RETRY_503_DEFAULT_SECONDS;
  const clamped = Math.min(RETRY_503_MAX_SECONDS, Math.max(RETRY_503_MIN_SECONDS, seconds));
  return clamped * 1000;
}

function abortError(signal: AbortSignal): unknown {
  return signal.reason ?? new DOMException('The operation was aborted.', 'AbortError');
}

function waitOrAbort(ms: number, signal?: AbortSignal | null): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(abortError(signal));
      return;
    }
    const onAbort = () => {
      clearTimeout(timer);
      reject(abortError(signal as AbortSignal));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

/**
 * fetchJson for a GET that the server may answer with 503 + ``Retry-After``
 * while it computes a first result (bead enhancedchannelmanager-3s8xh.2:
 * GET /api/stats/providers/stream-usage and GET /api/streams/stale-ids).
 * A 503 is retried after its Retry-After delay (see retryAfterDelayMs), at
 * most RETRY_503_MAX_RETRIES times; the last 503 is thrown as usual. No other
 * status is retried here. Pass ``options.signal`` to cancel: an abort stops
 * both the request and the wait, and rejects with the abort reason.
 */
export async function fetchJsonRetrying503<T>(
  url: string,
  options?: RequestInit,
  logPrefix = 'API',
): Promise<T> {
  for (let attempt = 0; ; attempt++) {
    try {
      return await fetchJson<T>(url, options, logPrefix);
    } catch (error) {
      if (!(error instanceof HttpError) || error.status !== 503 || attempt >= RETRY_503_MAX_RETRIES) {
        throw error;
      }
      const delayMs = retryAfterDelayMs(error.retryAfter);
      logger.info(`${logPrefix} 503, retrying in ${delayMs}ms (${attempt + 1}/${RETRY_503_MAX_RETRIES}): ${url}`);
      await waitOrAbort(delayMs, options?.signal);
    }
  }
}

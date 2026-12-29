import { HttpError } from '../services/httpClient';

/**
 * The message to show when a configuration write fails.
 *
 * The tag, normalization and dummy-EPG write routes and the M3U upload are
 * admin-only when authentication is enabled (bead
 * enhancedchannelmanager-f88y3.8), as is every other M3U account, filter,
 * profile, server-group, refresh and group-settings write (bead
 * enhancedchannelmanager-f88y3.10), but their buttons are still rendered for a
 * signed-in non-admin. A refused write must say WHY it was refused rather than
 * read like a server fault, so a 403 keeps the caller's own context and names
 * the missing role. Every other failure gets the caller's fallback unchanged.
 */
export function configWriteErrorMessage(err: unknown, fallback: string): string {
  if (err instanceof HttpError && err.status === 403) {
    return `${fallback}: administrator access is required`;
  }
  return fallback;
}

/**
 * Validation for whole-day / whole-count retention inputs, shared by the
 * backup retention fields and the Database Cleanup settings retention fields.
 *
 * Returns an operator-facing message, or null when the value is a valid whole
 * number between 1 and ``max``.
 */
export function validateRetentionInteger(raw: string, max: number): string | null {
  const text = raw.trim();
  if (!/^-?\d+$/.test(text)) return 'Enter a whole number.';
  const n = Number.parseInt(text, 10);
  if (n < 1) return 'Enter a number that is at least 1.';
  if (n > max) return `Enter a number no larger than ${max}.`;
  return null;
}

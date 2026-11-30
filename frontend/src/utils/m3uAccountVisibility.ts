/**
 * Shared "is this M3U account displayable" predicate.
 *
 * Dispatcharr seeds a provider-internal pseudo-account named "custom" (any
 * casing) that must never surface to the operator. Every consumer goes
 * through these helpers so there is exactly one definition.
 *
 * PO decision 2026-08-19 (bead 6qvts): the account is filtered from EVERY
 * list/select surface. Id-to-name lookups (rendering the owner of a stream
 * or change row) stay unfiltered. Accepted tradeoffs, recorded so they are
 * not rediscovered as bugs:
 *   1. The predicate stays keyed on the literal account NAME. An operator who
 *      names a real account "Custom" will have it silently hidden, and the
 *      exclusion breaks if Dispatcharr ever renames its internal bucket. The
 *      PO chose consistency over de-fragilising the key.
 *   2. There is NO way to target manually-added streams from a Channel
 *      Pipeline provider condition or a stream picker. That is intended.
 */

/** Name of the hidden pseudo-account, compared case-insensitively. */
const HIDDEN_ACCOUNT_NAME = 'custom';

/** True when the account should appear in operator-facing lists and selects. */
export function isDisplayableM3UAccount(account: { name: string }): boolean {
  return account.name.toLowerCase() !== HIDDEN_ACCOUNT_NAME;
}

/** Displayable AND active: accounts that Refresh All and capacity badges act on. */
export function isActiveDisplayableM3UAccount(account: {
  name: string;
  is_active: boolean;
}): boolean {
  return account.is_active && isDisplayableM3UAccount(account);
}

/**
 * Ratchet of var() references that resolve only through their fallback: the
 * token is undefined in at least one theme where the rule applies. Counts per
 * file and token.
 *
 * ZERO since bead enhancedchannelmanager-xx1cn: every site was either pointed at
 * a token defined in :root and every theme, or the token was defined. The audit
 * fails on any new fallback-only reference and on any entry added here, so do
 * not grandfather a site. Use a defined token, or define the token in :root and
 * in the light and high-contrast blocks of index.css.
 */
export const FALLBACK_MASKED_BASELINE: Readonly<Record<string, number>> = {};

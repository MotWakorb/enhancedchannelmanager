/**
 * Escape every regex metacharacter in `text` so it matches itself literally.
 * Safe for both the browser's RegExp and the backend's Python `re` engine.
 */
export function escapeRegex(text: string): string {
  return text.replace(/[\\^$.|?*+()[\]{}]/g, '\\$&');
}

/** The anchored exact-match pattern for an M3U group name: `^<escaped name>$`. */
export function exactGroupPattern(groupName: string): string {
  return `^${escapeRegex(groupName)}$`;
}

/**
 * Between the anchors: plain characters, or a backslash plus a non-alphanumeric
 * character (an escaped literal such as `\.` or `\/`). Anything else (an
 * unescaped metacharacter, or an escape like `\d` or `\b`) is not a literal.
 */
const ESCAPED_LITERAL_BODY = /^(?:[^\\^$.|?*+()[\]{}]|\\[^A-Za-z0-9])*$/;

/**
 * True when `pattern` is `^…$` with only escaped literals between the anchors,
 * so it can match exactly one name (ignoring case). A trailing `\$` is an
 * escaped dollar, not an anchor, and is rejected because the body then ends
 * in a lone backslash.
 */
export function isExactLiteralPattern(pattern: string): boolean {
  if (pattern.length < 2 || !pattern.startsWith('^') || !pattern.endsWith('$')) return false;
  return ESCAPED_LITERAL_BODY.test(pattern.slice(1, -1));
}

/**
 * The patterns in `patterns` that cover `groupName`: anchored escaped-literal
 * patterns that match it case-insensitively, however they were escaped
 * (`^SPORTS$` and `^A\/B$` both count). Free-form regexes never count, so
 * a broad pattern such as `^Sports.*$` does not mark a row as ticked.
 */
export function coveringPatterns(patterns: string[], groupName: string): string[] {
  return patterns.filter((p) => {
    if (!isExactLiteralPattern(p)) return false;
    try {
      return new RegExp(p, 'i').test(groupName);
    } catch {
      return false;
    }
  });
}

/**
 * The pattern rewritten so the browser's RegExp can check it: the backend
 * matches with Python's `regex` engine, whose inline flags `(?i)`, named
 * groups `(?P<name>...)` / `(?P=name)` and anchors `\A` / `\Z` JavaScript
 * rejects (bead w17a3, review L5). For the quick check only; the stored
 * pattern is unchanged.
 */
export function browserCheckablePattern(pattern: string): string {
  return pattern
    .replace(/^\(\?[aiLmsux]+\)/, '')
    .replace(/\(\?P</g, '(?<')
    .replace(/\(\?P=(\w+)\)/g, '\\k<$1>')
    .replace(/\\A/g, '^')
    .replace(/\\Z/g, '$');
}

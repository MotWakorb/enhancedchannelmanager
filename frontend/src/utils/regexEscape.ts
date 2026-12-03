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

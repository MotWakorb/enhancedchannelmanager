/**
 * Reset a dialog's state while it renders, never in an effect afterwards.
 *
 * Many dialogs clear or prefill their fields in a `useEffect` keyed on
 * `isOpen` or on the record being edited. An effect runs AFTER the dialog is
 * already on screen. When a click opens the dialog React runs that effect
 * before it handles the next input, but when the dialog opens from an async
 * update (an edit button that fetches the record first, a list that loads)
 * the effect is scheduled for later. A click or keystroke can land in that
 * gap, and the late reset then wipes it: a radio goes blank, a typed
 * character vanishes (bead enhancedchannelmanager-e5inp; the first case was
 * the numbering-conflict dialog, bead enhancedchannelmanager-h2b95).
 *
 * This hook stores the key the state was last reset for, and when the key
 * differs it calls `reset` during the render itself, so React re-renders with
 * the reset state before anything is committed. There is no gap for an
 * input to fall into. It also runs on the first render, as a mount effect
 * would. This is React's documented "adjusting state when a prop changes"
 * pattern.
 *
 * `reset` may only call this component's own state setters. Anything with a
 * side effect (a fetch, a parent callback such as `clearError`, focusing an
 * element) stays in an effect.
 *
 * @param key - The values that mean "this is a new form": usually `isOpen`
 *   and the id of the record being edited. Compared with `Object.is`, one by
 *   one, so pass ids rather than objects that a parent rebuilds on every
 *   render or poll: a new object would reset the form under the operator.
 * @param reset - Sets the state for the new key.
 */
import { useState } from 'react';

export function useResetWhenChanged(key: readonly unknown[], reset: () => void): void {
  const [seen, setSeen] = useState<readonly unknown[] | null>(null);
  if (
    seen === null
    || seen.length !== key.length
    || seen.some((value, index) => !Object.is(value, key[index]))
  ) {
    setSeen(key);
    reset();
  }
}

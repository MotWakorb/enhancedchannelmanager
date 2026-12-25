/**
 * Act on a dialog in the window between its commit and its passive effects.
 *
 * A dialog that resets or prefills its state in a `useEffect` does so after
 * it is already on screen. When the dialog is opened by a click, React runs
 * those effects before it handles the next input, so nothing is lost. When it
 * opens from an async update (a fetch result, a timer), the effects are
 * scheduled for later, and an operator's click or keystroke can land first;
 * the late reset then wipes it. A dialog that resets during render
 * (`useResetWhenChanged`) keeps it (bead enhancedchannelmanager-e5inp).
 *
 * - `OpensAsync`: opens a dialog the way an edit button that fetches first
 *   does, from a resolved promise.
 * - `actAsItAppears`: a MutationObserver callback is a microtask, so it runs
 *   after React commits the dialog and before React's scheduled passive
 *   effects: the window an input lands in on a busy page.
 *
 * Use native events (`click()`, `typeNatively`) inside the callback: it runs
 * while React is between commit and effects, where Testing Library's `act`
 * wrapper does not belong.
 */
import { useEffect, useState, type ReactNode } from 'react';

/** Set an input's value the way a keystroke does, and fire React's `input` event. */
export function typeNatively(element: Element, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), 'value')?.set;
  if (!setter) throw new Error('typeNatively needs an input, textarea or select');
  setter.call(element, value);
  element.dispatchEvent(new Event('input', { bubbles: true }));
}

/** Renders `dialog(false)`, then `dialog(true)` once a resolved promise settles. */
export function OpensAsync({ dialog }: { dialog: (open: boolean) => ReactNode }) {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    let live = true;
    void Promise.resolve().then(() => {
      if (live) setOpen(true);
    });
    return () => {
      live = false;
    };
  }, []);
  return dialog(open);
}

/**
 * Run `act` on the element matching `selector` as soon as it is in the DOM.
 * Returns a function that stops observing; call it in a `finally`.
 */
export function actAsItAppears<T extends Element = HTMLElement>(
  selector: string,
  act: (element: T) => void,
): () => void {
  const observer = new MutationObserver(() => {
    const element = document.querySelector<T>(selector);
    if (element) {
      observer.disconnect();
      act(element);
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
  return () => observer.disconnect();
}

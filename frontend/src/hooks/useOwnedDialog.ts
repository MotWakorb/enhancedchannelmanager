import { useId, useRef, type RefObject } from 'react';
import { useModalFocusLifecycle } from './useModalFocusLifecycle';

/**
 * Caller-owned identity and focus lifecycle for a single semantic dialog.
 * Pass `initialFocusRef` to land focus on a specific field on open. The
 * lifecycle runs on the first animation frame after mount; it only moves focus
 * when focus is not already inside the dialog, so a plain `autoFocus` field
 * mounted with the dialog keeps focus. Without `initialFocusRef` and without
 * such a field, focus lands on the first control (usually Close).
 */
export function useOwnedDialog(active = true, initialFocusRef?: RefObject<HTMLElement | null>) {
  const titleId = `${useId()}-title`;
  const containerRef = useRef<HTMLDivElement>(null);
  useModalFocusLifecycle({ containerRef, active, initialFocusRef });
  return { titleId, containerRef };
}

import { useId, useRef, type RefObject } from 'react';
import { useModalFocusLifecycle } from './useModalFocusLifecycle';

/**
 * Caller-owned identity and focus lifecycle for a single semantic dialog.
 * Pass `initialFocusRef` to land focus on a specific field on open: the
 * lifecycle runs after mount and overrides a plain `autoFocus` attribute,
 * focusing the first control (usually Close) instead.
 */
export function useOwnedDialog(active = true, initialFocusRef?: RefObject<HTMLElement | null>) {
  const titleId = `${useId()}-title`;
  const containerRef = useRef<HTMLDivElement>(null);
  useModalFocusLifecycle({ containerRef, active, initialFocusRef });
  return { titleId, containerRef };
}

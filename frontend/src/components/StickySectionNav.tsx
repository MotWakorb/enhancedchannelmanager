import { useCallback, useEffect, useRef, useState, type RefObject } from 'react';
import './StickySectionNav.css';

type SectionItem = { id: string; label: string };

const slug = (value: string) => value.toLowerCase().trim().replace(/[^a-z0-9]+/g, '-').replace(/(^-|-$)/g, '');
const preferredScrollBehavior = (): ScrollBehavior => window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth';
const requestedSection = () => new URLSearchParams(window.location.hash.split('?')[1] || '').get('section');

/**
 * Drops the `?section=` the URL is carrying, keeping the route it names.
 *
 * `ecm:route-replaced` is what tells `useHashRoute` this hash change was ours
 * and not a navigation — same contract as `activate()`. The history STATE is
 * preserved rather than nulled, because `useHashRoute` keeps its route index
 * there and nothing here is a navigation.
 */
function dropSectionFromHash() {
  const base = window.location.hash.split('?')[0];
  if (base === window.location.hash) return;
  window.history.replaceState(window.history.state, '', base);
  window.dispatchEvent(new CustomEvent('ecm:route-replaced', { detail: { hash: window.location.hash } }));
}

/** Disarms the re-alignment a container's in-flight smooth scroll has armed. */
const pendingRealign = new WeakMap<HTMLElement, () => void>();

/**
 * Scrolls `target` into view within `container` and nothing else.
 *
 * `scrollIntoView` cannot be constrained to one ancestor — it scrolls every
 * scrollable ancestor including the document. `overflow: hidden` on <html> only
 * blocks *user* scrolling, not programmatic scrolling, so on a route whose
 * content overflows the root box the page itself would slide under the fixed
 * shell and leave empty space below it. Scrolling the known container directly
 * is the only way to guarantee the shell stays put.
 *
 * `scroll-margin-top` is read off the target so the offset that `scrollIntoView`
 * used to honour still applies.
 *
 * A smooth scroll heads for the absolute destination computed here. If the
 * layout above the target changes while it runs (Settings' gated load
 * removing its "Settings loading" banner, measured at 62px), scroll anchoring
 * corrects scrollTop and the remaining frames undo the correction, leaving the
 * target off its place (bead enhancedchannelmanager-70yrj). So a smooth scroll
 * arms one re-alignment for its `scrollend`: instant, and only when the
 * target's position in the scrolled content moved in the meantime. Reader
 * input cancels it, so it never fights someone who has taken over the scroll.
 */
function scrollWithinContainer(container: HTMLElement, target: HTMLElement, behavior: ScrollBehavior) {
  if (typeof container.scrollTo !== 'function') return;
  pendingRealign.get(container)?.();
  const contentOffset = () => {
    const margin = Number.parseFloat(getComputedStyle(target).scrollMarginTop) || 0;
    return container.scrollTop + target.getBoundingClientRect().top - container.getBoundingClientRect().top - margin;
  };
  const destination = contentOffset();
  container.scrollTo({ top: destination, behavior });
  const reachable = Math.max(0, Math.min(container.scrollHeight - container.clientHeight, destination));
  // An instant scroll is already done, and a no-op scroll fires no scrollend:
  // a later one would be the reader's.
  if (behavior !== 'smooth' || Math.abs(container.scrollTop - reachable) < 1) return;
  const readerInput = ['wheel', 'touchstart', 'pointerdown', 'keydown'] as const;
  const disarm = () => {
    container.removeEventListener('scrollend', realign);
    readerInput.forEach((type) => container.removeEventListener(type, disarm));
    if (pendingRealign.get(container) === disarm) pendingRealign.delete(container);
  };
  const realign = () => {
    disarm();
    const now = contentOffset();
    if (Math.abs(now - destination) > 1) container.scrollTo({ top: now, behavior: 'auto' });
  };
  container.addEventListener('scrollend', realign);
  readerInput.forEach((type) => container.addEventListener(type, disarm, { passive: true }));
  pendingRealign.set(container, disarm);
}

export function StickySectionNav({
  containerRef,
  selector,
  routeKey,
  placement = 'top',
}: {
  containerRef: RefObject<HTMLElement | null>;
  selector: string;
  routeKey: string;
  /**
   * 'top' is the original horizontal sticky bar above the content. 'rail'
   * moves the list into a sticky right-hand column, which occupies no vertical
   * space and therefore does not bound the content from above.
   */
  placement?: 'top' | 'rail';
}) {
  const [items, setItems] = useState<SectionItem[]>([]);
  const [activeId, setActiveId] = useState('');
  /** The `?section=` that named nothing on this page, once one has. */
  const [unresolvedSection, setUnresolvedSection] = useState('');
  /**
   * The `?section=` this mount has already acted on — the latch that makes the
   * deep link ONE SHOT PER NAVIGATION (bead enhancedchannelmanager-ue130).
   * A ref, not state: it must survive every re-render without causing one.
   */
  const honouredSection = useRef<string | null>(null);
  /** What the last discover() published, so an unchanged scan publishes nothing. */
  const discovered = useRef<{ elements: HTMLElement[]; items: SectionItem[] } | null>(null);

  useEffect(() => {
    const container = containerRef.current;
    if (!container || placement !== 'rail') return;
    // The scroll pane, rather than viewport/chrome constants, owns the rail's
    // available height. Keep this current when the shell or viewport resizes.
    const measure = () => {
      const style = getComputedStyle(container);
      const height = container.clientHeight - parseFloat(style.paddingTop || '0') - parseFloat(style.paddingBottom || '0');
      container.style.setProperty('--section-nav-available-height', `${Math.max(0, height)}px`);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(container);
    return () => {
      observer.disconnect();
      container.style.removeProperty('--section-nav-available-height');
    };
  }, [containerRef, placement]);

  const discover = useCallback(() => {
    const container = containerRef.current;
    if (!container) return;
    const elements: HTMLElement[] = [];
    const next = [...container.querySelectorAll<HTMLElement>(selector)].flatMap((section, index) => {
      const heading = section.querySelector<HTMLElement>('h2, h3');
      const label = section.dataset.sectionLabel || heading?.textContent?.trim();
      if (!label) return [];
      const generatedId = `${routeKey}-section-${slug(label) || index + 1}`;
      const id = section.dataset.sectionId
        || (section.id && !section.id.startsWith('settings-') ? section.id : generatedId);
      section.id = id;
      section.classList.add('sticky-section-target');
      elements.push(section);
      return [{ id, label }];
    });
    // The observer below also watches text and attributes (bead 0y596), so it
    // fires for every text change anywhere in the container, a live counter
    // included. Publishing a fresh `items` array each time would re-run every
    // effect keyed on it (scroll listener, ResizeObserver, deep-link logic).
    // Publish only when what the rail shows, or which elements it tracks,
    // actually changed.
    const previous = discovered.current;
    if (previous
      && previous.elements.length === elements.length
      && previous.elements.every((el, i) => el === elements[i]
        && previous.items[i].id === next[i].id
        && previous.items[i].label === next[i].label)) {
      return;
    }
    discovered.current = { elements, items: next };
    setItems(next);
    // A renamed section can carry a new id; keep the highlight on a real entry.
    setActiveId((current) => (current && next.some((item) => item.id === current)
      ? current
      : next[0]?.id || ''));
  }, [containerRef, routeKey, selector]);

  useEffect(() => {
    discovered.current = null;
    discover();
    const observer = new MutationObserver(discover);
    if (containerRef.current) {
      // Text and attribute changes are how a rename reaches the DOM: React
      // updates a lone text child through nodeValue, and `data-section-*` are
      // attributes. The filter is deliberately narrow. discover() itself writes
      // `id` and `class`, which are NOT in it, so its own writes cannot
      // re-trigger the observer.
      observer.observe(containerRef.current, {
        childList: true,
        subtree: true,
        characterData: true,
        attributes: true,
        attributeFilter: ['data-section-label', 'data-section-id'],
      });
    }
    return () => observer.disconnect();
  }, [containerRef, discover]);

  useEffect(() => {
    if (items.length === 0) return;
    const root = containerRef.current;
    if (!root) return;
    const sections = items.flatMap(({ id }) => {
      const element = document.getElementById(id);
      return element && root.contains(element) ? [element] : [];
    });
    let frame = 0;
    const updateCurrentSection = () => {
      frame = 0;
      const top = root.getBoundingClientRect().top;
      const requested = sections.find(section => section.id === honouredSection.current);
      if (requested) {
        const margin = Number.parseFloat(getComputedStyle(requested).scrollMarginTop) || 0;
        const destination = Math.max(0, Math.min(root.scrollHeight - root.clientHeight,
          root.scrollTop + requested.getBoundingClientRect().top - top - margin));
        // Several bottom cards can share a clamped destination. Keep the one
        // actually chosen there, including after reload or a task-data refresh.
        if (Math.abs(root.scrollTop - destination) < 1) {
          setActiveId(requested.id);
          return;
        }
      }
      // IntersectionObserver entries are only CHANGES, not the visible set.
      // Read the full current geometry once per scroll frame so direction and
      // callback history cannot select a newly entering neighbour (.19).
      // Retain the existing 72px reading boundary below the container top.
      const current = sections.find(section => section.getBoundingClientRect().bottom > top + 72);
      if (current) setActiveId(current.id);
    };
    const scheduleUpdate = () => {
      if (!frame) frame = requestAnimationFrame(updateCurrentSection);
    };
    root.addEventListener('scroll', scheduleUpdate, { passive: true });
    const observer = new ResizeObserver(scheduleUpdate);
    observer.observe(root);
    sections.forEach(section => observer.observe(section));
    scheduleUpdate();
    // ONE SHOT PER NAVIGATION, not a standing order.
    //
    // `discover()` returns a FRESH array on every DOM mutation in the
    // container, so `items` changes identity for the life of the page and this
    // effect re-runs with it. Without the latch the `?section=` sitting in the
    // URL is re-read and re-scrolled every time — measured on Settings →
    // Maintenance, a reader who had clicked a rail entry and scrolled back to
    // the top was thrown 2812px down when a backend-scheduled probe started,
    // and again when it ended, minutes after opening the page. 22fef24d
    // removed one CAUSE of a late `items` change; this removes the mechanism
    // (bead enhancedchannelmanager-ue130).
    //
    // The latch is keyed on the requested VALUE, so a URL naming a DIFFERENT
    // section still navigates — latching per mount would have traded the stray
    // scroll for a broken link. `activate()` marks its own target honoured for
    // the same reason: a click has already scrolled there.
    //
    // It is armed whether or not the target resolved. A section that is not
    // here now is exactly the one whose later arrival yanks the reader, and
    // every StickySectionNav consumer renders its sections from first paint
    // (22fef24d, 4af8f487) — so "not found now" means absent by design, not
    // still loading.
    const requested = requestedSection();
    if (requested && honouredSection.current !== requested) {
      honouredSection.current = requested;
      if (items.some((item) => item.id === requested)) {
        setUnresolvedSection('');
        setActiveId(requested);
        requestAnimationFrame(() => {
          const target = document.getElementById(requested);
          const container = containerRef.current;
          if (target && container) scrollWithinContainer(container, target, preferredScrollBehavior());
        });
      } else {
        // Failing silently left the reader at the top of the page with
        // `aria-current` on some unrelated section and no sign the link had
        // named anything. Say so, and stop the URL claiming a section this
        // page does not have — otherwise a reload revives the dead target and
        // the address bar propagates it to the next person.
        setUnresolvedSection(requested);
        dropSectionFromHash();
      }
    }
    return () => {
      observer.disconnect();
      root.removeEventListener('scroll', scheduleUpdate);
      cancelAnimationFrame(frame);
    };
  }, [containerRef, items]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container || items.length < 2) return;
    let frame = 0;
    const keepFocusedControlVisible = (event: FocusEvent) => {
      const focused = event.target as HTMLElement | null;
      if (!focused || !container.contains(focused)
        || focused.closest('.settings-pending-actions')) return;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const nav = container.querySelector<HTMLElement>('.sticky-section-nav');
        const pending = container.querySelector<HTMLElement>('.settings-pending-actions');
        const focusedRect = focused.getBoundingClientRect();
        if (focused.closest('.sticky-section-nav')) {
          // Native Tab may reveal only part of a button. Scroll just its list,
          // including the 2px outline + 2px offset, in either rendered layout.
          const list = focused.parentElement!;
          const bounds = list.getBoundingClientRect();
          // Scroll offsets can be rounded to whole pixels by the browser.
          if (focusedRect.top < bounds.top + 4) list.scrollTop -= Math.ceil(bounds.top + 4 - focusedRect.top);
          else if (focusedRect.bottom > bounds.bottom - 4) list.scrollTop += Math.ceil(focusedRect.bottom - bounds.bottom + 4);
          if (focusedRect.left < bounds.left + 4) list.scrollLeft -= Math.ceil(bounds.left + 4 - focusedRect.left);
          else if (focusedRect.right > bounds.right - 4) list.scrollLeft += Math.ceil(focusedRect.right - bounds.right + 4);
          return;
        }
        // Decide from geometry, not the `placement` prop: the rail reverts to a
        // top bar below a CSS breakpoint, so the prop alone would misdescribe
        // the rendered layout. A nav only bounds the control from above when it
        // actually sits over the same horizontal band.
        const navRect = nav?.getBoundingClientRect();
        const navOverlapsHorizontally = navRect
          && focusedRect.right > navRect.left + 1
          && focusedRect.left < navRect.right - 1;
        const topBoundary = navOverlapsHorizontally
          ? navRect.bottom
          : container.getBoundingClientRect().top;
        const bottomBoundary = pending?.getBoundingClientRect().top ?? container.getBoundingClientRect().bottom;
        if (focusedRect.top < topBoundary + 8) {
          container.scrollTop -= topBoundary + 8 - focusedRect.top;
        } else if (focusedRect.bottom > bottomBoundary - 8) {
          container.scrollTop += focusedRect.bottom - bottomBoundary + 8;
        }
      });
    };
    container.addEventListener('focusin', keepFocusedControlVisible);
    return () => {
      cancelAnimationFrame(frame);
      container.removeEventListener('focusin', keepFocusedControlVisible);
    };
  }, [containerRef, items.length]);

  // Below two sections there is nothing to navigate — including, deliberately,
  // no place to put the notice below. A one-section page cannot be deep-linked
  // wrongly in a way worth reporting: the reader is already looking at the only
  // section there is. The stale `?section=` is still dropped by the effect.
  if (items.length < 2) return null;
  const activate = (id: string) => {
    setActiveId(id);
    // A click IS a navigation, and it has done its own scrolling — record it so
    // the next `items` change does not repeat it (bead ue130). It also settles
    // the "that link named nothing" notice: the reader has now chosen a
    // section, so the failed one no longer needs answering.
    honouredSection.current = id;
    setUnresolvedSection('');
    const base = window.location.hash.split('?')[0];
    // State preserved, not nulled — same contract as `dropSectionFromHash`
    // above. `useHashRoute` keeps its route index here, and an entry without
    // one is an entry Back/Forward cannot be rewound to.
    window.history.replaceState(window.history.state, '', `${base}?section=${encodeURIComponent(id)}`);
    window.dispatchEvent(new CustomEvent('ecm:route-replaced', { detail: { hash: window.location.hash } }));
    const target = document.getElementById(id);
    const container = containerRef.current;
    if (target && container) scrollWithinContainer(container, target, preferredScrollBehavior());
  };
  return <nav className={`sticky-section-nav placement-${placement}`} aria-label="On this page">
    {/* `.micro-label` (shared/common.css § 24) owns the size, weight, case and
        tracking. See StickySectionNav.css for why it is a class here rather
        than declarations there (bead enhancedchannelmanager-6z299). */}
    <span className="micro-label">On this page</span>
    <div>
      {items.map((item) => <button
        type="button"
        key={item.id}
        aria-current={activeId === item.id ? 'location' : undefined}
        onClick={() => activate(item.id)}
      >{item.label}</button>)}
    </div>
    {/* Always rendered, empty until there is something to say: a live region
        has to be in the DOM before its text changes for the change to be
        announced. `:empty` hides it, so an empty region costs no layout — not
        even the flex gap (bead enhancedchannelmanager-ue130). */}
    <p className="sticky-section-nav-notice" role="status">
      {unresolvedSection ? 'That link named a section that is not on this page.' : ''}
    </p>
  </nav>;
}
